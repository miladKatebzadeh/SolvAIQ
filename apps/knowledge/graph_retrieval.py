"""Bounded GraphRAG increment over an explicitly configured dependency graph.

Graph topology is operator-declared, not inferred from telemetry or model
text. Only the incident-linked controlled diagnostic path calls this module.
"""
import hashlib
import json
import os
import re
from collections import deque
from dataclasses import dataclass

from django.conf import settings
from django.db.models.functions import Length

from apps.knowledge import bm25
from apps.knowledge.ingestion import chunk_markdown, parse_front_matter
from apps.knowledge.models import KnowledgeDocument
from apps.knowledge.retrieval import _STOPWORDS
from apps.incidents.models import Incident

MAX_CONFIG = 65536
MAX_NODES = 100
MAX_EDGES = 200
MAX_VISITED = 12
MAX_PATH_EDGES = 16
MAX_HOPS = 2
MAX_DOCS = 12
MAX_BODY = 262144
MAX_PASSAGE = 1200
MAX_HITS = 3
NODE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}\Z')
GENERIC = frozenset(('docker','jenkins','prometheus','alertmanager','container','service',
    'incident','resource','check','review','investigate','please','error','failure','failed',
    'خطا','بررسی','سرویس','مشکل'))


@dataclass(frozen=True)
class Graph:
    nodes: dict
    edges: tuple
    targets: dict


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate graph key.')
        result[key] = value
    return result


def parse_graph(raw):
    """Strict deployment-owned schema; no free-form edge descriptions."""
    try:
        if not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_CONFIG:
            raise ValueError
        obj = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(obj, dict) or set(obj) != {'version','nodes','edges'} or type(obj['version']) is not int or obj['version'] != 1:
            raise ValueError
        nodes, edges = obj['nodes'], obj['edges']
        if not isinstance(nodes,list) or not 1 <= len(nodes) <= MAX_NODES or not isinstance(edges,list) or len(edges)>MAX_EDGES:
            raise ValueError
        node_map, targets = {}, {}
        for node in nodes:
            if not isinstance(node,dict) or set(node) != {'id','source','resource','document_ids'}:
                raise ValueError
            key, source, resource, docs = (node[k] for k in ('id','source','resource','document_ids'))
            if (not isinstance(key,str) or not NODE_ID.fullmatch(key) or key in node_map
                    or not isinstance(source,str) or source not in Incident.Source.values
                    or not isinstance(resource,str) or not resource or len(resource)>255
                    or resource != resource.strip() or any(ord(c)<32 or ord(c)==127 for c in resource)
                    or (source,resource) in targets
                    or not isinstance(docs,list) or len(docs)>8
                    or any(type(pk) is not int or not 1<=pk<=2**63-1 for pk in docs)
                    or len(set(docs))!=len(docs)):
                raise ValueError
            targets[(source,resource)] = key
            node_map[key] = tuple(sorted(docs))
        pairs = set()
        for edge in edges:
            if not isinstance(edge,dict) or set(edge) != {'from','to','relation'} or edge['relation']!='depends_on':
                raise ValueError
            left,right = edge['from'],edge['to']
            if (not isinstance(left,str) or not isinstance(right,str) or left not in node_map
                    or right not in node_map or left==right or (left,right) in pairs):
                raise ValueError
            pairs.add((left,right))
        return Graph(node_map,tuple(sorted(pairs)),targets)
    except (ValueError,TypeError,KeyError,UnicodeError,RecursionError,OverflowError):
        raise ValueError('Invalid OpsHub dependency graph configuration.') from None


def traverse(graph, root):
    """Deterministic outgoing BFS, preserving provenance and bounding cycles."""
    adjacency = {}
    for left,right in graph.edges:
        adjacency.setdefault(left,[]).append(right)
    paths = {root:(root,)}
    queue = deque([root])
    while queue:
        left = queue.popleft()
        if len(paths[left])-1 >= MAX_HOPS:
            continue
        for right in adjacency.get(left,()):
            if right in paths:
                continue
            if len(paths)>=MAX_VISITED:
                break
            paths[right] = paths[left]+(right,)
            queue.append(right)
    # Return the BFS tree only: every selected node has a complete path.
    edges = [{'from':path[-2],'to':path[-1],'relation':'depends_on'}
        for path in paths.values() if len(path)>1][:MAX_PATH_EDGES]
    return paths,edges


def _passages(graph, paths, query):
    terms = set(bm25.tokenize(str(query or '')[:bm25.MAX_QUERY_CHARS], _STOPWORDS))-GENERIC
    if not terms:
        return []
    terms = set(sorted(terms)[:bm25.MAX_TERMS])
    bindings = {}
    for node,path in paths.items():
        for pk in graph.nodes[node]:
            if pk not in bindings and len(bindings)<MAX_DOCS:
                bindings[pk]=(node,path)
    docs = KnowledgeDocument.objects.filter(pk__in=bindings,archived_at__isnull=True,
        collection__archived_at__isnull=True).annotate(_chars=Length('content')).filter(
            _chars__lte=MAX_BODY).only('id','content').order_by('pk')
    hits = []
    for doc in docs:
        try:
            _,body = parse_front_matter(doc.content)
        except (ValueError,TypeError,RecursionError):
            continue
        node,path = bindings[doc.pk]
        best = None
        for idx,chunk in enumerate(chunk_markdown(body)):
            if not chunk or len(chunk)>MAX_PASSAGE:
                continue
            matched = terms.intersection(bm25.tokenize(chunk,_STOPWORDS))
            if not matched:
                continue
            # Choose one best chunk per linked document; graph distance is a
            # tie break, not a measure of causal likelihood.
            key = (-len(matched),len(path),doc.pk,idx)
            if best is None or key<best[0]:
                best = (key,{'document_id':doc.pk,'chunk':idx,'node':node,'path':list(path),
                    'sha256':hashlib.sha256(chunk.encode('utf-8')).hexdigest(),'text':chunk})
        if best is not None:
            hits.append(best)
    hits.sort(key=lambda row:row[0])
    return [item for _,item in hits[:MAX_HITS]]


def retrieve(job, actor):
    from apps.dashboard.workflow import enabled, proposer
    if (not settings.OPSHUB_RAG_GRAPH_ENABLED or not enabled() or os.getenv('OPSHUB_WORKSPACE_ID')
            or not proposer(actor) or actor.pk!=job.owner_id or not job.incident_id
            or not actor.has_perms(['knowledge.view_knowledgedocument','knowledge.view_knowledgecollection',
                'incidents.view_incident'])):
        return None
    graph = parse_graph(settings.OPSHUB_RAG_GRAPH_JSON)
    incident = job.incident
    root = graph.targets.get((incident.source,incident.resource))
    result = {'algorithm':'declared_dependency_bfs_v1','status':'unmapped','root':root,
        'nodes':[],'edges':[],'references':[],
        'note':'Operator-declared dependencies and linked documentation, not live topology, causation, recovery or authorization.'}
    if root is None:
        return result
    paths,edges = traverse(graph,root)
    result.update(status='matched',nodes=list(paths),edges=edges,
        references=_passages(graph,paths,incident.title+' '+job.question))
    return result


def audit_projection(result):
    """Keep paths and citations in the job, not copied runbook passages."""
    return {**result,'references':[{k:v for k,v in ref.items() if k!='text'}
        for ref in result['references']]}

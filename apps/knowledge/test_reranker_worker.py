"""Optional dependency smoke test; no downloaded or trained model."""
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(os.getenv('OPSHUB_TEST_RERANKER') == '1', 'Optional CPU model dependencies required')
class WorkerSmokeTest(unittest.TestCase):
    def test_real_local_single_output_model(self):
        from tokenizers import Tokenizer
        from tokenizers.models import WordPiece
        from tokenizers.pre_tokenizers import Whitespace
        from transformers import BertConfig, BertForSequenceClassification, PreTrainedTokenizerFast
        with tempfile.TemporaryDirectory() as temp:
            vocab = {token:i for i,token in enumerate(['[PAD]','[UNK]','[CLS]','[SEP]','[MASK]',
                'memory','pressure','release','rollback'])}
            tokenizer = Tokenizer(WordPiece(vocab, unk_token='[UNK]'))
            tokenizer.pre_tokenizer = Whitespace()
            fast = PreTrainedTokenizerFast(tokenizer_object=tokenizer,
                unk_token='[UNK]', pad_token='[PAD]', cls_token='[CLS]',
                sep_token='[SEP]', mask_token='[MASK]', model_max_length=384)
            fast.save_pretrained(temp)
            config = BertConfig(vocab_size=len(vocab),hidden_size=32,num_hidden_layers=1,
                num_attention_heads=2,intermediate_size=64,num_labels=1)
            BertForSequenceClassification(config).save_pretrained(temp,safe_serialization=True)
            env = dict(os.environ,HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',
                TOKENIZERS_PARALLELISM='false',OMP_NUM_THREADS='1',MKL_NUM_THREADS='1')
            result = subprocess.run([sys.executable,'-m','apps.knowledge.reranker_worker',temp],
                input=json.dumps({'query':'memory','passages':['memory pressure','release rollback']}),
                text=True,capture_output=True,check=True,timeout=60,env=env)
            scores = json.loads(result.stdout)
            self.assertEqual(len(scores),2)
            self.assertTrue(all(type(s) in (int,float) and math.isfinite(s) for s in scores))

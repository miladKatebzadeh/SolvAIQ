from django import forms
from django.forms import BaseFormSet, formset_factory
from apps.mcp.action_schema import catalog_for, MAX_ACTIONS
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from django.conf import settings
from .feedback import guidance
from . import remediation_rehearsal, remediation_preflight, remediation_dispatch, recovery_escalation, remediation_stop
from .models import DiagnosticJob, HealingAssessment
from . import controlled_rollback, compensation, healing_policy
from apps.mcp.models import SystemSetting
from .views import operator_view
from .workflow import (WorkflowConflict, actions_for, current_policy, effective_state, eligible, enabled,
    propose, proposer, reviewer, transition, verifier, visible)


class PlanForm(forms.Form):
    steps = forms.CharField(max_length=4000, widget=forms.Textarea(attrs={'rows': 6}),
        label='Manual remediation steps')
    rollback = forms.CharField(max_length=4000, widget=forms.Textarea(attrs={'rows': 4}),
        label='Rollback plan and stop conditions')
    verification = forms.CharField(max_length=4000, widget=forms.Textarea(attrs={'rows': 4}),
        label='Verification criteria')
    confirm = forms.BooleanField(label='I reviewed the evidence and wrote a manual plan; AI suggestions are not authorization.')


class StructuredActionForm(forms.Form):
    kind = forms.ChoiceField(choices=(), label='Action type')
    evidence_index = forms.TypedChoiceField(choices=(), coerce=int, label='Supporting analysis evidence')
    rationale = forms.CharField(max_length=500, widget=forms.Textarea(attrs={'rows': 2}))
    window_minutes = forms.IntegerField(required=False, min_value=5, max_value=60,
        help_text='Only for Observe metric trend; leave empty for other actions.')

    def __init__(self, *args, source, evidence, **kwargs):
        super().__init__(*args, **kwargs)
        self.catalog = catalog_for(source)
        self.fields['kind'].choices = [('', 'Select action')] + [(k, v['label']) for k, v in self.catalog.items()]
        self.fields['evidence_index'].choices = [('', 'Select evidence')] + [
            (str(i), text[:160]) for i, text in enumerate(evidence)
            if isinstance(text, str) and text.strip() and len(text) <= 1000]

    def clean(self):
        data = super().clean()
        kind, window = data.get('kind'), data.get('window_minutes')
        if kind in self.catalog:
            if self.catalog[kind]['window'] and window is None:
                self.add_error('window_minutes', 'A metric observation window is required.')
            elif not self.catalog[kind]['window'] and window is not None:
                self.add_error('window_minutes', 'Leave empty for this action.')
        return data


class ActionFormSet(BaseFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        selected = [f.cleaned_data for f in self.forms if f.cleaned_data]
        if not selected:
            raise forms.ValidationError('Select at least one structured action.')
        if len({item['kind'] for item in selected}) != len(selected):
            raise forms.ValidationError('Do not repeat the same action type.')

    def selections(self):
        return [{'kind': d['kind'], 'parameters': {'window_minutes': d['window_minutes']}
            if d['window_minutes'] is not None else {}, 'rationale': d['rationale'],
            'evidence_index': d['evidence_index']}
            for f in self.forms if (d := f.cleaned_data)]


StructuredActions = formset_factory(StructuredActionForm, formset=ActionFormSet,
    extra=MAX_ACTIONS, max_num=MAX_ACTIONS, absolute_max=MAX_ACTIONS, validate_max=True)


class TransitionForm(forms.Form):
    ai_rating = forms.ChoiceField(required=False, choices=[('helpful', 'Helpful'), ('unhelpful', 'Unhelpful')])
    action = forms.ChoiceField(choices=[(key, key) for key in
        ('approve', 'approve_checks', 'run_checks', 'reject', 'start', 'report', 'pass', 'fail', 'cancel')])
    expected_state = forms.CharField(max_length=24)
    expected_digest = forms.RegexField(regex=r'^[0-9a-f]{64}$')
    note = forms.CharField(max_length=2000)
    confirm = forms.BooleanField()


def _available():
    if not enabled():
        raise Http404


@operator_view
@require_safe
def plans(request):
    _available()
    if not (proposer(request.user) or reviewer(request.user) or verifier(request.user)):
        raise PermissionDenied
    page = Paginator(visible(request.user).select_related('incident', 'owner'), 25).get_page(request.GET.get('page'))
    return render(request, 'dashboard/plans.html', {'page': page,
        'rows': [(plan, effective_state(plan)) for plan in page],
        'stop_control': remediation_stop.panel(request.user), 'healing_enabled': healing_policy.available()})


@operator_view
@require_http_methods(['GET', 'POST'])
def plan_create(request, job_id):
    _available()
    if not proposer(request.user):
        raise PermissionDenied
    job = get_object_or_404(DiagnosticJob.objects.select_related('incident'), pk=job_id, owner=request.user)
    if not eligible(job):
        return render(request, 'dashboard/plan_form.html', {'job': job,
            'unavailable': 'Run a fresh successful incident analysis with evidence first.'}, status=409)
    data = request.POST if request.method == 'POST' else None
    form = PlanForm(data)
    action_forms = StructuredActions(data, prefix='actions', form_kwargs={
        'source': job.incident.source, 'evidence': job.result['evidence']})
    if request.method == 'POST' and all((form.is_valid(), action_forms.is_valid())):
        try:
            plan = propose(request.user, job.pk, steps=form.cleaned_data['steps'],
                rollback=form.cleaned_data['rollback'], verification=form.cleaned_data['verification'],
                actions=action_forms.selections())
        except WorkflowConflict as exc:
            form.add_error(None, str(exc))
        else:
            return redirect('dashboard:plan_detail', pk=plan.pk)
    return render(request, 'dashboard/plan_form.html', {'form': form, 'job': job, 'action_forms': action_forms,
        'feedback': guidance(job, request.user)},
        status=400 if request.method == 'POST' else 200)


@operator_view
@require_safe
def plan_detail(request, pk):
    _available()
    plan = get_object_or_404(visible(request.user).select_related('incident', 'owner'), pk=pk)
    policy = current_policy(plan, request.user)
    return render(request, 'dashboard/plan_detail.html', {'plan': plan, 'policy': policy,
        'state': effective_state(plan), 'actions': actions_for(plan, request.user, policy=policy),
        'can_rate': (settings.OPSHUB_AGENTIC_FEEDBACK_ENABLED and plan.state == 'verify'
            and plan.owner_id != request.user.pk and verifier(request.user)
            and bool(plan.report_snapshot.get('action_candidates'))),
        'events': plan.events.all(), 'rehearsal': remediation_rehearsal.panel(plan, request.user),
        'preflight': remediation_preflight.panel(plan, request.user),
        'live_dispatch': remediation_dispatch.panel(plan, request.user),
        'recovery_escalation': recovery_escalation.panel(plan, request.user),
        'compensation': compensation.panel(plan, request.user),
        'healing_policy': healing_policy.panel(plan)})


@operator_view
@require_POST
def plan_transition(request, pk):
    _available()
    get_object_or_404(visible(request.user), pk=pk)
    form = TransitionForm(request.POST)
    if not form.is_valid():
        return render(request, 'dashboard/plan_error.html', {'pk': pk,
            'error': 'Provide confirmation, a note and the current plan revision.'}, status=400)
    data = form.cleaned_data
    try:
        transition(request.user, pk, action=data['action'], expected_state=data['expected_state'],
            expected_digest=data['expected_digest'], note=data['note'], ai_rating=data['ai_rating'])
    except WorkflowConflict as exc:
        return render(request, 'dashboard/plan_error.html', {'pk': pk, 'error': str(exc)}, status=409)
    if data['action'] == 'run_checks':
        messages.info(request, 'Isolated attempt recorded. Check step results before proceeding.')
        return redirect('dashboard:plan_detail', pk=pk)
    messages.success(request, 'Workflow state recorded. No infrastructure command was executed.')
    return redirect('dashboard:plan_detail', pk=pk)


@operator_view
@require_POST
def plan_rehearsal(request, pk):
    if not remediation_rehearsal.available():
        raise Http404
    get_object_or_404(visible(request.user), pk=pk)
    action=request.POST.get('action')
    revision=request.POST.get('revision','')
    if action not in ('grant','simulate') or request.POST.get('confirm')!='yes':
        return render(request,'dashboard/plan_error.html',{'pk':pk,
            'error':'Explicit simulation-only confirmation is required.'},status=400)
    try:
        if action=='grant':
            remediation_rehearsal.grant(request.user,pk,revision)
        else:
            remediation_rehearsal.simulate(request.user,pk,revision)
    except WorkflowConflict as exc:
        return render(request,'dashboard/plan_error.html',{'pk':pk,'error':str(exc)},status=409)
    messages.success(request,'Simulation grant or receipt recorded. No provider was called or change authorized.')
    return redirect('dashboard:plan_detail',pk=pk)


@operator_view
@require_POST
def plan_preflight(request,pk):
    if not remediation_preflight.available():
        raise Http404
    get_object_or_404(visible(request.user),pk=pk)
    if request.POST.get('confirm')!='yes':
        return render(request,'dashboard/plan_error.html',{'pk':pk,
            'error':'Explicit read-only inspection confirmation is required.'},status=400)
    try:
        attempt=remediation_preflight.run(request.user,pk,request.POST.get('revision',''))
    except WorkflowConflict as exc:
        return render(request,'dashboard/plan_error.html',{'pk':pk,'error':str(exc)},status=409)
    messages.info(request,'Read-only inspection: '+attempt.status+'. No change authorized.')
    return redirect('dashboard:plan_detail',pk=pk)


@operator_view
@require_POST
def plan_dispatch(request,pk):
    if not remediation_dispatch.available():
        raise Http404
    get_object_or_404(visible(request.user),pk=pk)
    action=request.POST.get('action')
    if action not in ('grant','dispatch') or request.POST.get('confirm')!='restart':
        return render(request,'dashboard/plan_error.html',{'pk':pk,
            'error':'Explicit live restart confirmation is required.'},status=400)
    try:
        if action=='grant':
            row=remediation_dispatch.grant(request.user,pk,request.POST.get('revision',''))
        else:
            row=remediation_dispatch.dispatch(request.user,pk,request.POST.get('revision',''))
    except WorkflowConflict as exc:
        return render(request,'dashboard/plan_error.html',{'pk':pk,'error':str(exc)},status=409)
    messages.info(request,'Live restart request: '+row.status+'. This is not proof of execution or recovery.')
    return redirect('dashboard:plan_detail',pk=pk)


@operator_view
@require_POST
def plan_escalation(request, pk):
    _available()
    get_object_or_404(visible(request.user), pk=pk)
    if request.POST.get('confirm') != 'acknowledge':
        return render(request, 'dashboard/plan_error.html', {'pk': pk,
            'error': 'Explicit acknowledgement is required.'}, status=400)
    try:
        recovery_escalation.acknowledge(request.user, pk, request.POST.get('revision', ''),
            request.POST.get('note', ''))
    except WorkflowConflict as exc:
        return render(request, 'dashboard/plan_error.html', {'pk': pk, 'error': str(exc)}, status=409)
    messages.info(request, 'Failure handoff acknowledged. No rollback, restart, recovery claim or fence release.')
    return redirect('dashboard:plan_detail', pk=pk)


@operator_view
@require_POST
def emergency_stop(request):
    # Stopping does not require live dispatch or workflow enablement.
    action = request.POST.get('action')
    if request.POST.get('confirm') != action:
        return render(request, 'dashboard/stop_error.html',
            {'error': 'Explicit interlock confirmation is required.'}, status=400)
    try:
        remediation_stop.change(request.user, action, request.POST.get('epoch', ''), request.POST.get('note', ''))
    except WorkflowConflict as exc:
        return render(request, 'dashboard/stop_error.html', {'error': str(exc)}, status=409)
    messages.info(request, 'Secure dispatch interlock updated. Gateway local enable file must be controlled separately.')
    return redirect('dashboard:stop_status')


@operator_view
@require_safe
def stop_status(request):
    from .workflow import staff
    if not staff(request.user) or not (request.user.has_perm('dashboard.stop_remediation')
            or request.user.has_perm('dashboard.resume_remediation')):
        raise PermissionDenied
    return render(request, 'dashboard/stop_status.html', {'stop_control': remediation_stop.panel(request.user)})


@require_http_methods(['GET'])
def gateway_stop_state(request):
    current = remediation_stop.gateway_epoch(request.headers.get('Authorization', ''))
    response = JsonResponse({'epoch': current}, status=200 if current else 503)
    response['Cache-Control'] = 'no-store, private'
    return response


@operator_view
@require_POST
def plan_compensation(request, pk):
    _available()
    get_object_or_404(visible(request.user), pk=pk)
    action = request.POST.get('action')
    if request.POST.get('confirm') != 'manual_only':
        return render(request, 'dashboard/plan_error.html', {'pk': pk, 'error': 'Manual-only confirmation required.'}, status=400)
    try:
        if action == 'propose':
            compensation.propose(request.user, pk, request.POST.get('revision', ''), request.POST.get('note', ''))
        else:
            compensation.advance(request.user, pk, action, request.POST.get('revision', ''), request.POST.get('note', ''))
    except WorkflowConflict as exc:
        return render(request, 'dashboard/plan_error.html', {'pk': pk, 'error': str(exc)}, status=409)
    messages.info(request, 'Manual evidence recorded. No external action or fence release.')
    return redirect('dashboard:plan_detail', pk=pk)


@operator_view
@require_http_methods(['GET', 'POST'])
def config_rollback(request):
    if not controlled_rollback.available():
        raise Http404
    actor = request.user
    can_propose = actor.has_perms(['dashboard.run_configrollback', 'mcp.change_systemsetting'])
    if not (can_propose or actor.has_perm('dashboard.review_configrollback')
            or actor.has_perm('dashboard.verify_configrollback')):
        raise PermissionDenied
    if request.method == 'POST':
        if request.POST.get('confirm') != 'config_only':
            return render(request, 'dashboard/stop_error.html', {'error': 'Explicit configuration-only confirmation required.'}, status=400)
        try:
            action = request.POST.get('action')
            if action == 'propose':
                try:
                    version = int(request.POST.get('version', ''))
                except (ValueError, TypeError):
                    raise WorkflowConflict('Current configuration version required.') from None
                controlled_rollback.propose(actor, request.POST.get('before', ''), version,
                    request.POST.get('after', ''))
            else:
                case = get_object_or_404(controlled_rollback.visible(actor), pk=request.POST.get('case') if (request.POST.get('case') or '').isdigit() else 0)
                controlled_rollback.advance(actor, case.pk, action, request.POST.get('revision', ''))
        except WorkflowConflict as exc:
            return render(request, 'dashboard/stop_error.html', {'error': str(exc)}, status=409)
        messages.info(request, 'Configuration case updated. No external infrastructure command executed.')
        return redirect('dashboard:config_rollback')
    setting = SystemSetting.objects.filter(key=controlled_rollback.KEY).first()
    page = Paginator(controlled_rollback.visible(actor).order_by('-pk'), 25).get_page(request.GET.get('page'))
    return render(request, 'dashboard/config_rollback.html', {'setting': setting, 'can_propose': can_propose,
        'rows': [(row, controlled_rollback.actions(row, actor)) for row in page], 'page': page})


@operator_view
@require_safe
def healing_assessments(request):
    if not healing_policy.available():
        raise Http404
    if not request.user.has_perm('dashboard.view_healing_policy'):
        raise PermissionDenied
    rows = HealingAssessment.objects.select_related('incident').order_by('-evaluated_at', '-pk')
    page = Paginator(rows, 25).get_page(request.GET.get('page'))
    return render(request, 'dashboard/healing_assessments.html', {'page': page})

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .models import DiagnosticJob
from .views import operator_view
from .workflow import (WorkflowConflict, actions_for, effective_state, eligible, enabled,
    propose, proposer, reviewer, transition, verifier, visible)


class PlanForm(forms.Form):
    steps = forms.CharField(max_length=4000, widget=forms.Textarea(attrs={'rows': 6}),
        label='Manual remediation steps')
    rollback = forms.CharField(max_length=4000, widget=forms.Textarea(attrs={'rows': 4}),
        label='Rollback plan and stop conditions')
    verification = forms.CharField(max_length=4000, widget=forms.Textarea(attrs={'rows': 4}),
        label='Verification criteria')
    confirm = forms.BooleanField(label='I reviewed the evidence and wrote a manual plan; AI suggestions are not authorization.')


class TransitionForm(forms.Form):
    action = forms.ChoiceField(choices=[(key, key) for key in
        ('approve', 'reject', 'start', 'report', 'pass', 'fail', 'cancel')])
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
        'rows': [(plan, effective_state(plan)) for plan in page]})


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
    form = PlanForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            plan = propose(request.user, job.pk, steps=form.cleaned_data['steps'],
                rollback=form.cleaned_data['rollback'], verification=form.cleaned_data['verification'])
        except WorkflowConflict as exc:
            form.add_error(None, str(exc))
        else:
            return redirect('dashboard:plan_detail', pk=plan.pk)
    return render(request, 'dashboard/plan_form.html', {'form': form, 'job': job},
        status=400 if request.method == 'POST' else 200)


@operator_view
@require_safe
def plan_detail(request, pk):
    _available()
    plan = get_object_or_404(visible(request.user).select_related('incident', 'owner'), pk=pk)
    return render(request, 'dashboard/plan_detail.html', {'plan': plan,
        'state': effective_state(plan), 'actions': actions_for(plan, request.user),
        'events': plan.events.all()})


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
            expected_digest=data['expected_digest'], note=data['note'])
    except WorkflowConflict as exc:
        return render(request, 'dashboard/plan_error.html', {'pk': pk, 'error': str(exc)}, status=409)
    messages.success(request, 'Workflow state recorded. No infrastructure command was executed.')
    return redirect('dashboard:plan_detail', pk=pk)

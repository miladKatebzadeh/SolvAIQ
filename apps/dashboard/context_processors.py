from .workflow import enabled


def workflow(request):
    return {'workflow_enabled': enabled()}

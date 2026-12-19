from accounts.services import active_membership

def workspace(request):
    membership = active_membership(request) if request.user.is_authenticated else None
    return {"active_membership": membership}

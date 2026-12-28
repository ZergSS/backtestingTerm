"""Backend client for the private build manager, not a Docker client."""
import socket
from time import monotonic

from app.strategies.isolated.broker import SocketLines
from app.strategies.isolated.manager_protocol import MAX_MANAGER_REQUEST,MAX_MANAGER_REPLY
from app.strategies.isolated.protocol import SandboxError,encode,decode


class ManagerError(Exception):
    def __init__(self,message,status=503):
        super().__init__(message)
        self.status=status


def manager_request(path,request):
    if path is None:
        raise ManagerError("Python environment manager unavailable")
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            sock.connect(str(path))
            lines=SocketLines(sock)
            deadline=monotonic()+5
            lines.write(encode(request,MAX_MANAGER_REQUEST),deadline)
            response=decode(lines.read(MAX_MANAGER_REPLY,deadline),MAX_MANAGER_REPLY)
    except (OSError,EOFError,SandboxError) as exc:
        raise ManagerError("Python environment manager unavailable") from exc
    if "error" in response:
        status=response.get("status")
        raise ManagerError(str(response["error"])[:1000],status if status in (409,422) else 503)
    if set(response)!={"job"}:
        raise ManagerError("Invalid environment manager response")
    return response

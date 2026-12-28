"""Desktop-control status API (W7).

Surfaces run-bound desktop ownership for the in-app indicator. The status
read is deliberately cheap — it never spawns the native helper; permission
setup is reported by the computer-use skill and the tools themselves.
"""

from fastapi import APIRouter, Depends

from ..auth import require_operator
from ..desktop.registry import desktop_registry
from ..models.operator import Operator

router = APIRouter(prefix="/api/desktop", tags=["desktop"])


@router.get("/status")
async def get_status(_: Operator = Depends(require_operator)) -> dict:
    return desktop_registry.status()

"""FastAPI application for outage-safe accessible route guidance."""

from __future__ import annotations

from fastapi import Body, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from .models import (
    ConfirmRequest,
    GuidanceRequest,
    GuidanceResponse,
    OutageRequest,
    PlanResponse,
)
from .service import (
    SessionError,
    confirm_completion,
    create_guidance,
    read_guidance,
    report_outage,
)
from .shuttle_api import router as shuttle_router
from .shuttle_service import ShuttleError

tags_metadata = [
    {
        "name": "planning",
        "description": "提交无障碍通道图并计算停运保证方案。",
    },
    {
        "name": "guidance",
        "description": "引路会话中的逐步确认、电梯停运报告和状态查询。",
    },
    {
        "name": "shuttle",
        "description": (
            "接驳车轮椅位登记、名单、司机查询与确认登车。"
            "确认前会保证名单上其余访客（含未到站者）仍可全部合法就位，"
            "并发确认以最新名单串行裁决。"
        ),
    },
    {
        "name": "system",
        "description": "健康检查。",
    },
]

app = FastAPI(
    title="轮椅访客引路与接驳车登车 API",
    version="1.1.0",
    description=(
        "两部分能力：\n\n"
        "1. **引路规划**：提交无障碍通道图、起点、出口接驳点和可用分钟数，"
        "规划器保证至多一台电梯停运时仍可准时到达。\n\n"
        "2. **接驳车登车**：在 `/docs` 登记一辆车的上车接驳点、下车站顺序和两列轮椅位"
        "（每列最多 5 位，按从里到门口填写各车位可固定的轮椅规格）；名单最多 10 人，"
        "填写引路会话号、轮椅规格和下车站。每列从最里面的空位开始就位，靠门乘客须先于"
        "或同站于里面乘客下车。司机可查询已上车名单与当前全部可确认的访客×车位组合；"
        "确认时指定一人一位，访客须已到接驳点且未上车，并且确认后名单其余访客（含未到站者）"
        "仍能全部合法就位。确认过的车位固定；并发确认在服务端按最新名单串行裁决，"
        "失败不影响已确认安排。"
    ),
    openapi_tags=tags_metadata,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(shuttle_router)


@app.exception_handler(SessionError)
async def session_error_handler(_request: Request, error: SessionError) -> JSONResponse:
    detail = {
        "code": error.code,
        "message": error.message,
    }
    detail.update(error.extra)
    return JSONResponse(status_code=error.status_code, content={"detail": detail})


@app.exception_handler(ShuttleError)
async def shuttle_error_handler(_request: Request, error: ShuttleError) -> JSONResponse:
    detail = {
        "code": error.code,
        "message": error.message,
    }
    detail.update(error.extra)
    return JSONResponse(status_code=error.status_code, content={"detail": detail})


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["system"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/api/guidance/plan",
    response_model=PlanResponse,
    tags=["planning"],
    summary="提交通道图并开始有保证的引路规划",
)
def plan_route(request: GuidanceRequest) -> PlanResponse:
    """Create a session only when an all-outage guaranteed route exists."""

    return create_guidance(request)


@app.get(
    "/api/sessions/{session_id}",
    response_model=GuidanceResponse,
    tags=["guidance"],
    summary="查看当前位置、下一段和剩余分钟数",
)
def read_session(session_id: str) -> GuidanceResponse:
    return read_guidance(session_id)


@app.post(
    "/api/sessions/{session_id}/confirm",
    response_model=GuidanceResponse,
    tags=["guidance"],
    summary="确认走完当前路段",
)
def confirm_segment(
    session_id: str,
    payload: ConfirmRequest | None = Body(default=None),
) -> GuidanceResponse:
    return confirm_completion(session_id, payload)


@app.post(
    "/api/sessions/{session_id}/outage",
    response_model=GuidanceResponse,
    tags=["guidance"],
    summary="在当前梯口准备搭乘时报告该梯停运",
)
def report_current_outage(
    session_id: str,
    payload: OutageRequest | None = Body(default=None),
) -> GuidanceResponse:
    return report_outage(session_id, payload)

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import mindmap
from tutor import TutorError

router = APIRouter(tags=["mindmap"])


class MindmapRequest(BaseModel):
    use_llm: bool = True
    allow_cloud_fallback: bool = False


@router.get("/mindmap/{video_id}")
async def get_mindmap(video_id: str):
    try:
        data = await asyncio.to_thread(mindmap.load_cached, video_id)
    except TutorError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if not data:
        raise HTTPException(status_code=404, detail="No mind map has been generated for this lecture yet.")
    return data


@router.post("/mindmap/{video_id}/generate")
async def generate_mindmap(video_id: str, request: MindmapRequest):
    try:
        return await asyncio.to_thread(
            mindmap.generate_mindmap,
            video_id,
            use_llm=request.use_llm,
            allow_cloud_fallback=request.allow_cloud_fallback,
        )
    except TutorError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

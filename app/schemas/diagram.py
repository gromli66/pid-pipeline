"""
Diagram Schemas - Pydantic модели для API.
"""

from datetime import datetime
from typing import Optional, List
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import DiagramStatus


class DiagramUploadResponse(BaseModel):
    """Ответ на загрузку диаграммы."""
    uid: UUID
    number: int
    project_code: str
    status: DiagramStatus
    filename: str
    # Метаданные листа (0014, В10): None — «неизвестна / не указан».
    station: Optional[str] = None
    sheet_type: Optional[str] = None
    designation_type: Optional[str] = None


class UploadOption(BaseModel):
    """Пункт выпадающего списка: код (в БД) и подпись (для оператора)."""
    code: str
    name: str


class UploadOptionsResponse(BaseModel):
    """Что можно выбрать при загрузке листа (В10, В9)."""
    stations: List[str]
    sheet_types: List[UploadOption]
    designation_types: List[UploadOption]


class DiagramStatusResponse(BaseModel):
    """Ответ для polling статуса."""
    status: DiagramStatus
    error_message: Optional[str] = None
    error_stage: Optional[str] = None
    cvat_task_id: Optional[int] = None
    cvat_job_id: Optional[int] = None
    detection_count: Optional[int] = None
    updated_at: datetime


class DiagramResponse(BaseModel):
    """Полная информация о диаграмме."""
    model_config = ConfigDict(from_attributes=True)
    
    uid: UUID
    number: int
    project_code: str
    original_filename: str
    status: DiagramStatus
    
    error_message: Optional[str] = None
    error_stage: Optional[str] = None
    
    cvat_task_id: Optional[int] = None
    cvat_job_id: Optional[int] = None
    
    image_width: Optional[int] = None
    image_height: Optional[int] = None
    
    detection_count: Optional[int] = None
    validated_detection_count: Optional[int] = None
    segmentation_pixels: Optional[int] = None
    junction_count: Optional[int] = None
    bridge_count: Optional[int] = None
    node_count: Optional[int] = None
    edge_count: Optional[int] = None

    # Метаданные листа (0014): None у станции — «станция неизвестна».
    station: Optional[str] = None
    sheet_type: Optional[str] = None
    designation_type: Optional[str] = None
    
    created_at: datetime
    updated_at: datetime


class DiagramListResponse(BaseModel):
    """Список диаграмм с пагинацией."""
    items: List[DiagramResponse]
    total: int
    skip: int
    limit: int


class ProcessingStageResponse(BaseModel):
    """Информация об одном этапе обработки (для UI)."""
    model_config = ConfigDict(from_attributes=True)

    id: int
    stage_type: str
    status: str
    attempt: int
    celery_task_id: Optional[str] = None
    error_message: Optional[str] = None
    error_traceback: Optional[str] = None
    error_code: Optional[str] = None
    failed_step: Optional[str] = None
    current_step: Optional[str] = None  # Волна B: под-шаг бегущей стадии
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    duration_seconds: Optional[float] = None


class StagesResponse(BaseModel):
    """Список этапов обработки диаграммы."""
    stages: List[ProcessingStageResponse]

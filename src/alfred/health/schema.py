"""Contrato v1 de los datos que envía la app «Alfred Salud» desde el móvil.

Solo admite números, fechas y códigos enteros de Health Connect, nunca texto libre: lo que otra
app escriba en Health Connect (títulos o notas de un entreno) no puede llegar al prompt. Todo
campo desconocido se rechaza.

Cada día es un día local del móvil:
- `steps`, `active_kcal` y `heart_rate`: agregados del día (Health Connect ya quita duplicados).
- `resting_hr` y `hrv`: registros cuya hora cae en ese día.
- `sleep`: sesiones que terminan ese día (la noche del 13 al 14 va en el día 14).
- `exercise`: sesiones que empiezan ese día.
"""

from datetime import date, timedelta
from typing import List, Literal, Optional

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

MAX_DAYS = 31
MAX_SESSION = timedelta(hours=24)


class _Strict(BaseModel):
    # strict: sin conversiones implícitas ("123" no vale como número)
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _Interval(_Strict):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _check_interval(self) -> "_Interval":
        if not self.start < self.end <= self.start + MAX_SESSION:
            raise ValueError("intervalo inválido")
        return self


class HeartRateSummary(_Strict):
    min: int = Field(ge=20, le=250)
    avg: float = Field(ge=20, le=250)
    max: int = Field(ge=20, le=250)


class RestingHeartRate(_Strict):
    time: AwareDatetime
    bpm: int = Field(ge=20, le=200)


class HeartRateVariability(_Strict):
    time: AwareDatetime
    rmssd_ms: float = Field(ge=1, le=300)


class SleepStage(_Interval):
    stage: int = Field(ge=0, le=7)  # SleepSessionRecord.STAGE_TYPE_*


class SleepSession(_Interval):
    stages: List[SleepStage] = Field(default_factory=list, max_length=500)


class ExerciseSession(_Interval):
    type: int = Field(ge=0, le=999)  # ExerciseSessionRecord.EXERCISE_TYPE_*


class HealthDay(_Strict):
    date: date
    steps: Optional[int] = Field(default=None, ge=0, le=200_000)
    active_kcal: Optional[float] = Field(default=None, ge=0, le=20_000)
    heart_rate: Optional[HeartRateSummary] = None
    resting_hr: List[RestingHeartRate] = Field(default_factory=list, max_length=100)
    hrv: List[HeartRateVariability] = Field(default_factory=list, max_length=3000)
    sleep: List[SleepSession] = Field(default_factory=list, max_length=10)
    exercise: List[ExerciseSession] = Field(default_factory=list, max_length=50)


class HealthPayload(_Strict):
    version: Literal[1]
    days: List[HealthDay] = Field(min_length=1, max_length=MAX_DAYS)

    @model_validator(mode="after")
    def _unique_days(self) -> "HealthPayload":
        if len({day.date for day in self.days}) != len(self.days):
            raise ValueError("días repetidos")
        return self

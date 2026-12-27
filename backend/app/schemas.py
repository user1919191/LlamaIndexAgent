import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from app.core.security import validate_password, validate_username


def validate_email(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) or len(value) > 254:
        raise ValueError("invalid email")
    return value


class RegisterRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)
    nickname: str | None = Field(default=None, max_length=64)
    email: str | None = None
    school: str | None = Field(default=None, max_length=128)
    major: str | None = Field(default=None, max_length=128)

    @field_validator("username")
    @classmethod
    def username_value(cls, value: str) -> str:
        return validate_username(value)

    @field_validator("password")
    @classmethod
    def password_value(cls, value: str) -> str:
        return validate_password(value)

    @field_validator("email")
    @classmethod
    def email_value(cls, value: str | None) -> str | None:
        return validate_email(value)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("username")
    @classmethod
    def username_value(cls, value: str) -> str:
        return validate_username(value)


class ProfileUpdateRequest(BaseModel):
    nickname: str | None = Field(default=None, max_length=64)
    email: str | None = None
    school: str | None = Field(default=None, max_length=128)
    major: str | None = Field(default=None, max_length=128)

    model_config = ConfigDict(extra="forbid")

    @field_validator("email")
    @classmethod
    def email_value(cls, value: str | None) -> str | None:
        return validate_email(value)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_new_password(self):
        self.new_password = validate_password(self.new_password)
        if self.old_password == self.new_password:
            raise ValueError("new password must differ from old password")
        return self


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    docIds: list[StrictInt] | None = None
    topK: StrictInt = Field(default=8, ge=1, le=20)

    model_config = ConfigDict(extra="forbid")


class ExtractRequest(BaseModel):
    docIds: list[StrictInt] | None = None
    dimKeys: list[str] | None = None
    extractionMode: Literal['RULES', 'RULES_LLM'] = 'RULES_LLM'
    modelRef: str | None = Field(default=None, max_length=160)

    model_config = ConfigDict(extra="forbid")


class RetryExtractionRequest(BaseModel):
    dimKeys: list[str] | None = None
    forceRefresh: bool = False
    extractionMode: Literal['RULES', 'RULES_LLM'] = 'RULES_LLM'
    modelRef: str | None = Field(default=None, max_length=160)

    model_config = ConfigDict(extra="forbid")

"""Member profile edits and the Finance details frozen with a claim."""

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class ProfileUpdateInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    contact_email: EmailStr
    etransfer_email: EmailStr
    team: str = Field(min_length=1, max_length=100)
    address: str = Field(min_length=1, max_length=500)


class ClaimProfile(BaseModel):
    # These aliases are part of stored claim snapshots and existing review hashes.
    model_config = ConfigDict(
        str_strip_whitespace=True, from_attributes=True, validate_by_name=True
    )

    name: str
    contact_email: EmailStr = Field(alias="email")
    etransfer_email: EmailStr = Field(alias="e_transfer_email")
    address: str
    team: str

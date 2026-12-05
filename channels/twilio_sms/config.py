from pydantic import Field

from channels._shared.service_channel import HttpServiceConfig


class TwilioConfig(HttpServiceConfig):
    account_sid: str = Field(default="", description="Twilio Account SID")
    auth_token: str = Field(
        default="", repr=False, description="账户主 Auth Token", json_schema_extra={"value_type": "password"}
    )
    from_number: str = Field(default="", description="具备 SMS/MMS 能力的 E.164 号码")
    public_url: str = Field(
        default="",
        description="控制台回调的公开 HTTPS 频道根地址，含 /api/channels/twilio_sms，控制台的 POST 收信地址在其后追加 /webhook",
    )


CONFIG_MODEL = TwilioConfig

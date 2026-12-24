"""Default endpoints and client constants.

Everything here is *configurable* at runtime (config.json / environment
variables); these are only defaults.

The account access key pair below is the one the official Loomy client itself
ships inside ``resources/.env.prod`` (a client-side constant that is present in
every installation, obfuscated with a passphrase that is hard-coded next to it
in ``electron/utils/env-file-crypto.js``).  It is used to sign requests to the
iFlytek *account* service, which is what turns "log in with a phone number"
into a plain HTTP call.  Override it with ``access_key_id`` /
``access_key_secret`` in config.json or with the ``LOOMY_AK_ID`` /
``LOOMY_AK_SECRET`` environment variables if your client ships different ones.
"""

from __future__ import annotations

# ---------------------------------------------------------------- upstreams

#: Model gateway (OpenAI-compatible: /chat/completions, /models, /embeddings, ...)
DEFAULT_MODEL_BASE = "https://loomyad.xunfei.cn/api/v1"

#: iFlytek account service (login / userinfo)
DEFAULT_ACCOUNT_BASE = "https://account.xfinfr.com"

DEFAULT_ACCOUNT_APPID = "GM3LOOMY"

#: Client-shipped signing constants for the account service.
DEFAULT_ACCESS_KEY_ID = "2thryby66wxi53sk"
DEFAULT_ACCESS_KEY_SECRET = "zsak6eadrbawz683wf5r3m2snrwj868r"

#: Sent as the ``loomy-version`` header.  Aligned with the latest desktop
#: client (2.0.2, 2026-12-11) — the gateway only checks it is present, but
#: keeping it current avoids looking like a stale build.
DEFAULT_LOOMY_VERSION = "2.0.2"

#: Passphrase used by the client to obfuscate ``resources/.env.prod``
#: (hard-coded in ``electron/utils/env-file-crypto.js`` of the client).
ENV_CRYPT_MAGIC = "LOOMYENC1"
ENV_CRYPT_PASSPHRASE = "loomy::env::3f9c1d2a7b6e4f08::local-obfuscation::v1"

#: Where the client keeps its data on Windows (``<root>/<sha256(user)[:12]>``).
CLIENT_PUBLIC_ROOT = r"C:\Users\Public\Loomy"

# ---------------------------------------------------------------- account

#: The client always asks for a 14-day session; there is no refresh token.
SESSION_EXPIRE_SECONDS = 14 * 24 * 3600

DEVICE_ID = "web"
WEB_MODEL_ID = "Web"
CLIENT_VERSION = "1.0.0"
#: The 2.0.2 client picks the platform suffix at runtime; we run on Windows.
CLIENT_UA = "Loomy|Desktop|Electron|Windows"

#: Prefix of the promotions device id the client derives from the machine
#: fingerprint (``loomy-campus-fp-<sha256(machineId)>``).  It is sent only with
#: ``/points/activation`` and ``/points/first-login`` bodies — never with chat
#: requests — but it is the one field that is device-scoped by design.
CAMPUS_DEVICE_ID_PREFIX = "loomy-campus-"

#: The upstream runs the provider's own content inspection and answers HTTP 403
#: with these markers when it rejects the *payload* — not the credentials.  Such
#: a response must never drop a session or cool an account down: the session is
#: still valid, and rotating only burns the pool (every account sees the same
#: body and gets rejected identically).  Observed shape:
#: ``{"error":{"message":"内容可能包含敏感信息，无法处理，请调整后重试",
#: "type":"data_inspection_failed","code":403,
#: "metadata":{"provider_name":"alibaba-dashscope"}}}``
CONTENT_FAULT_MARKERS = ("data_inspection_failed", "内容可能包含敏感信息")

#: The upstream answers HTTP 200 with ``code != 000000`` and one of these
#: descriptions when the *account itself* has been disabled upstream (banned /
#: suspended).  Unlike a dead session this is not recoverable by re-login, so
#: the account must be flagged and taken out of routing instead of being
#: cooldown-retried every cycle.  Observed shape:
#: ``{"code":"100xxx","desc":"账号已被停用","data":{}}``
BANNED_MARKERS = ("账号已被停用", "账号已停用", "该账号已被停用", "账号被封禁",
                  "账号已被封禁", "账号被禁用", "账号已注销")

#: ``X-Loomy-Request-Purpose`` values understood by the upstream (17 total).
REQUEST_PURPOSES = (
    "chat.message", "chat.title", "pet.comment", "pet.reward",
    "kb.vision", "kb.audio", "kb.summary", "kb.embed",
    "search.web", "image.generate", "assistant.completion", "assistant.asr-correct",
    "memory.extract", "memory.recall", "memory.dream",
    "skill.evolution", "skill.curator",
)

#: Model ids the upstream lists as video generators.  Measured 2026-11-30:
#: /chat/completions answers them with a *text screenplay* ("I can't generate
#: actual video"), billed at the text rate, and no /videos endpoint exists.
#: Routing prefers ``config.video_accounts`` for these ids (only 8 of the 27
#: accounts that list them can actually answer), and the catalogue reports
#: text output while keeping the upstream's claim aside.
VIDEO_MODEL_IDS = ("seedance-2-0", "seedance-2-0-fast", "seedance-2-5")

# ---------------------------------------------------------------- models

#: Fallback catalogue, used when the upstream /models call fails.  Aligned with
#: the live 2.0.2 catalogue (2026-12-24): the upstream removed MiniMax-M3 /
#: Kimi-k2.6 / qwen-3.8-max / mimo-v2.5 / spark-x and added Hy4-Flash and
#: deepseek-v4.1-flash-1214.  Video ids are filtered out of the advertised
#: list (see ``VIDEO_MODEL_IDS``).  The live catalogue no longer ships the
#: ``(xN.N)`` multiplier suffix, so ``multiplier`` is omitted here too.
FALLBACK_MODELS = (
    {"id": "GLM-5.3-Flash", "name": "GLM 5.3 Flash",
     "context_length": 1048576, "max_output_tokens": 131072,
     "modalities": ["text", "image", "video"]},
    {"id": "Hy-Image-3.5-preview", "name": "Hy image 3.5 preview",
     "context_length": 100000, "modalities": ["text", "image"]},
    {"id": "Hy4-Flash", "name": "Hy4 Flash",
     "context_length": 1000000, "max_output_tokens": 64000,
     "modalities": ["text", "image"]},
    {"id": "auto", "name": "自动",
     "context_length": 1048576, "max_output_tokens": 393216,
     "modalities": ["text", "image"]},
    {"id": "deepseek-v4.1-flash-1214", "name": "DeepSeek V4.1 Flash 1214",
     "context_length": 1000000, "max_output_tokens": 393216,
     "modalities": ["text", "image"]},
    {"id": "doubao-seedream-5-lite", "name": "Doubao seedream 5 lite",
     "context_length": 128000, "max_output_tokens": 131072,
     "modalities": ["text", "image"]},
    {"id": "doubao-seedream-5.5", "name": "doubao-seedream-5.5",
     "context_length": 0, "modalities": ["text", "image"]},
    {"id": "qwen3.8-flash", "name": "Qwen 3.8 Flash",
     "context_length": 1000000, "max_output_tokens": 131072,
     "modalities": ["text", "image", "video"]},
    {"id": "spark-x2.6", "name": "Spark X2.6",
     "context_length": 1048576, "max_output_tokens": 131072,
     "modalities": ["text"]},
)

DEFAULT_MODEL = "deepseek-v4.1-flash-1214"

#: Minimum AES-GCM tag / iv / salt sizes from the client's crypto module.
SALT_LEN, IV_LEN, TAG_LEN, KEY_LEN = 16, 12, 16, 32

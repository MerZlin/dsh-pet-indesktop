"""对话窗模型切换的数据与后台拉取：一级模型列表、二级 API 服务商。

配置键保持既有语义：``ai_service`` = 当前对话服务，``ai_model`` = 模型覆盖
（空串表示跟随该服务在 ``api.json`` 里的默认模型）。模型列表只在用户打开
菜单或主动刷新时从当前服务 ``/v1/models`` 拉取，不落盘。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Signal

from ...api.credentials import KeyringCredentials
from ...api.models import ModelListError, list_models
from ...api.store import ApiStore

API_CREDENTIAL_OWNER = "core.api"
MODEL_FETCH_TIMEOUT_S = 3.0

_MODEL_ERROR_TEXT = {
    "unconfigured": "服务未配置地址",
    "auth": "认证失败，请检查 API Key",
    "network": "无法连接模型服务",
    "protocol": "服务返回了无法识别的模型列表",
    "empty": "服务没有返回任何模型",
    "timeout": "获取模型列表超时",
}


def model_error_text(reason: object) -> str:
    return _MODEL_ERROR_TEXT.get(str(reason or ""), "获取模型列表失败")


@dataclass(frozen=True)
class ServiceOption:
    service_id: str
    label: str


@dataclass(frozen=True)
class ModelMenuState:
    service_id: str = ""
    service_name: str = ""
    default_model: str = ""
    override: str = ""
    models: tuple[str, ...] = ()
    services: tuple[ServiceOption, ...] = ()
    loading: bool = False
    error: str = ""

    @property
    def current_model(self) -> str:
        return self.override or self.default_model


def api_store_for(host, config=None) -> ApiStore:
    store = getattr(host, "api_store", None)
    if store is not None:
        return store
    cached = getattr(host, "_chat_model_api_store", None)
    if cached is not None:
        return cached
    root = getattr(host, "root", None)
    if root is None and config is not None:
        root = getattr(config, "root", None)
    base = Path(str(root)) if root else Path.cwd()
    cached = ApiStore(base)
    try:
        setattr(host, "_chat_model_api_store", cached)
    except Exception:  # noqa: BLE001 - 只读宿主对象可能拒绝挂属性
        pass
    return cached


def credentials_for(host):
    credentials = getattr(host, "api_credentials", None)
    if credentials is not None:
        return credentials
    return KeyringCredentials()


def list_chat_services(host, config=None) -> tuple[ServiceOption, ...]:
    store = api_store_for(host, config)
    options: list[ServiceOption] = []
    try:
        services = store.services()
    except Exception:  # noqa: BLE001 - 坏 api.json 不应该拖垮对话窗
        services = ()
    for service in services:
        label = str(getattr(service, "name", "") or "").strip() or service.service_id
        options.append(ServiceOption(service_id=service.service_id, label=label))
    return tuple(options)


def resolve_chat_service(host, config):
    store = api_store_for(host, config)
    try:
        services = store.services()
    except Exception:  # noqa: BLE001
        return None
    if not services:
        return None
    configured = str(config.get("ai_service", "") or "").strip() if config is not None else ""
    if configured:
        for service in services:
            if service.service_id == configured:
                return service
    return services[0]


def service_option_for(host, config, service_id: str) -> ServiceOption | None:
    target = str(service_id or "").strip()
    for option in list_chat_services(host, config):
        if option.service_id == target:
            return option
    return None


def api_key_for(host, service_id: str) -> str:
    try:
        return str(credentials_for(host).get(API_CREDENTIAL_OWNER, str(service_id)) or "")
    except Exception:  # noqa: BLE001 - 钥匙串坏了按无密钥处理
        return ""


def model_cache_key(service) -> tuple[str, str, str]:
    return (
        str(getattr(service, "service_id", "") or ""),
        str(getattr(service, "base_url", "") or ""),
        str(getattr(service, "models_path", "") or "/v1/models"),
    )


def build_menu_state(
    host,
    config,
    *,
    cached_models: tuple[str, ...] = (),
    loading: bool = False,
    error: str = "",
) -> ModelMenuState:
    service = resolve_chat_service(host, config)
    services = list_chat_services(host, config)
    if service is None:
        return ModelMenuState(
            override=str(config.get("ai_model", "") or "").strip() if config is not None else "",
            services=services,
            loading=bool(loading),
            error=str(error or ""),
        )
    override = str(config.get("ai_model", "") or "").strip() if config is not None else ""
    default_model = str(getattr(service, "model", "") or "").strip()
    models: list[str] = []
    for name in (default_model, override, *tuple(cached_models or ())):
        text = str(name or "").strip()
        if text and text not in models:
            models.append(text)
    return ModelMenuState(
        service_id=service.service_id,
        service_name=str(getattr(service, "name", "") or "").strip() or service.service_id,
        default_model=default_model,
        override=override,
        models=tuple(models),
        services=services,
        loading=bool(loading),
        error=str(error or ""),
    )


class ModelListSignals(QObject):
    finished = Signal(object)


class ModelListWorker(QRunnable):
    """后台拉取一个服务的模型列表；不碰控件、不记密钥。"""

    def __init__(self, key, service, api_key: str, signals: ModelListSignals):
        super().__init__()
        self._key = key
        self._service = service
        self._api_key = str(api_key or "")
        self.signals = signals

    def run(self) -> None:
        try:
            models = list_models(
                self._service,
                self._api_key,
                timeout=MODEL_FETCH_TIMEOUT_S,
            )
            payload = (self._key, True, tuple(models))
        except ModelListError as exc:
            payload = (self._key, False, str(exc.reason or "protocol"))
        except Exception:  # noqa: BLE001 - 异常不许穿出 QRunnable
            payload = (self._key, False, "protocol")
        try:
            self.signals.finished.emit(payload)
        except RuntimeError:
            pass

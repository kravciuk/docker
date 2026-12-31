"""Метрики TP-Link Archer AX72 для VictoriaMetrics.

Общий трафик читается по UPnP без пароля при каждом опросе.
Данные по клиентам требуют входа в веб-интерфейс: раз в POLL_SECONDS
экспортёр входит, читает (ничего не меняет) и сразу выходит.
"""
import os
import re
import threading
import time
import urllib.request

from prometheus_client import start_http_server
from prometheus_client.core import REGISTRY, CounterMetricFamily, GaugeMetricFamily
from tplinkrouterc6u.client.ax72 import TplinkRouterAX72

HOST = os.environ.get("ROUTER_HOST", "192.168.0.1")
PASSWORD = os.environ["ROUTER_PASSWORD"]
UPNP_DESC = os.environ.get("UPNP_DESC", f"http://{HOST}:1900/vijaz/rootDesc.xml")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
# После неудачного входа ждём всё дольше, чтобы роутер не заблокировал вход
MAX_BACKOFF = 3600


def log(*args):
    print(time.strftime("%F %T"), *(str(a).replace(PASSWORD, "***") for a in args))


class Upnp:
    def __init__(self):
        self.services = {}

    def discover(self):
        with urllib.request.urlopen(UPNP_DESC, timeout=5) as r:
            xml = r.read(200_000).decode(errors="replace")
        base = "/".join(UPNP_DESC.split("/")[:3])
        self.services = {
            kind: url if url.startswith("http") else base + url
            for kind, url in re.findall(
                r"<serviceType>([^<]+)</serviceType>.*?<controlURL>([^<]+)</controlURL>", xml, re.S)
        }

    def call(self, service, action):
        kind = next(s for s in self.services if service in s)
        body = (
            '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{kind}"/></s:Body></s:Envelope>')
        req = urllib.request.Request(self.services[kind], body.encode(), {
            "SOAPAction": f'"{kind}#{action}"', "Content-Type": "text/xml"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return dict(re.findall(r"<(New\w+)>([^<]*)<", r.read(100_000).decode()))

    def read(self):
        if not self.services:
            self.discover()
        try:
            common = "WANCommonInterfaceConfig"
            out = {name: int(self.call(common, f"GetTotal{name}")[f"NewTotal{name}"])
                   for name in ("BytesReceived", "BytesSent", "PacketsReceived", "PacketsSent")}
            status = self.call("WANIPConnection", "GetStatusInfo")
            out["up"] = int(status["NewConnectionStatus"] == "Connected")
            out["uptime"] = int(status["NewUptime"])
            return out
        except Exception:
            self.services = {}  # адреса могли смениться после перезагрузки роутера
            raise


class Clients(threading.Thread):
    """Последний успешный снимок клиентов роутера."""

    def __init__(self):
        super().__init__(daemon=True)
        self.snapshot = None
        self.ok = 0
        self.last_success = 0

    def poll(self):
        router = TplinkRouterAX72(f"http://{HOST}", PASSWORD, "admin", None, True, 10)
        router._retry_login_on_403 = False
        router.authorize()
        try:
            devices = router.request(router._url_smart_network, "operation=loadDevice")
            status = router.request("admin/status?form=all&operation=read", "operation=read")
        finally:
            router.logout()
        return devices, status

    def run(self):
        failures = 0
        while True:
            started = time.time()
            delay = POLL_SECONDS
            try:
                self.snapshot = self.poll()
                self.ok, self.last_success = 1, time.time()
                if failures:
                    log("клиенты: снова читаются")
                failures = 0
            except Exception as e:
                failures += 1
                self.ok, self.snapshot = 0, None
                delay = min(POLL_SECONDS * 2 ** failures, MAX_BACKOFF)
                log(f"клиенты: ошибка, повтор через {delay} с:", str(e)[:400])
            time.sleep(max(1, delay - (time.time() - started)))


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class Collector:
    def __init__(self, clients):
        self.upnp = Upnp()
        self.clients = clients

    def collect(self):
        yield from self.collect_wan()
        yield from self.collect_clients()

    def collect_wan(self):
        try:
            wan = self.upnp.read()
        except Exception as e:
            log("UPnP: ошибка:", repr(e)[:300])
            wan = None
        yield GaugeMetricFamily("router_upnp_up", "UPnP роутера отвечает", value=int(wan is not None))
        if wan is None:
            return
        for name, key in (("receive_bytes", "BytesReceived"), ("transmit_bytes", "BytesSent"),
                          ("receive_packets", "PacketsReceived"), ("transmit_packets", "PacketsSent")):
            yield CounterMetricFamily(f"router_wan_{name}", "Счётчик WAN", value=wan[key])
        yield GaugeMetricFamily("router_wan_up", "Интернет подключён", value=wan["up"])
        yield GaugeMetricFamily("router_wan_uptime_seconds", "Время с подключения", value=wan["uptime"])

    def collect_clients(self):
        yield GaugeMetricFamily("router_clients_up", "Последний вход в роутер успешен", value=self.clients.ok)
        yield GaugeMetricFamily("router_clients_last_success_timestamp_seconds", "Последнее чтение клиентов",
                                value=self.clients.last_success)
        snapshot = self.clients.snapshot
        if snapshot is None:
            return
        devices, status = snapshot
        for name in ("cpu", "mem"):
            value = number(status.get(f"{name}_usage"))
            if value is not None:
                yield GaugeMetricFamily(f"router_{name}_usage_ratio", "Загрузка роутера, 0..1", value=value)

        # IP и диапазон меняются, поэтому они только в info: иначе счётчики рвались бы на новые ряды
        labels = ["mac", "client"]
        info = GaugeMetricFamily("router_client_info", "IP и подключение клиента", labels=labels + ["ip", "band"])
        for mac, device in {d["mac"]: d for d in devices if d.get("mac")}.items():
            info.add_metric([mac, device.get("deviceName") or mac, device.get("ip") or "",
                             device.get("deviceTag") or ""], 1)
        yield info
        fields = (
            (CounterMetricFamily("router_client_traffic_bytes", "Приём и отдача клиента вместе", labels=labels),
             "trafficUsage"),
            (GaugeMetricFamily("router_client_receive_bytes_per_second", "Скорость скачивания", labels=labels),
             "downloadSpeed"),
            (GaugeMetricFamily("router_client_transmit_bytes_per_second", "Скорость отдачи", labels=labels),
             "uploadSpeed"),
            (GaugeMetricFamily("router_client_signal_dbm", "Уровень Wi-Fi", labels=labels), "signal"),
            (GaugeMetricFamily("router_client_online_seconds", "Время в сети", labels=labels), "onlineTime"),
        )
        for family, key in fields:
            seen = set()
            for device in devices:
                mac, value = device.get("mac"), number(device.get(key))
                if not mac or value is None or mac in seen:
                    continue
                seen.add(mac)
                family.add_metric([mac, device.get("deviceName") or mac], value)
            yield family


if __name__ == "__main__":
    clients = Clients()
    clients.start()
    REGISTRY.register(Collector(clients))
    start_http_server(9120)
    log("слушаю :9120")
    threading.Event().wait()

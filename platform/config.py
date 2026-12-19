# -*- coding: utf-8 -*-
import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # relay/
APP_ROOT = os.path.join(BASE_DIR, "app")
DATA_ROOT = os.path.join(BASE_DIR, "data")
PLATFORM_DATA = os.path.join(BASE_DIR, "platform_data")
DIR_LOG = os.path.join(PLATFORM_DATA, "log")
COMMON_DB = os.path.join(PLATFORM_DATA, "common.db")
APPS_JSON = os.path.join(BASE_DIR, "apps.json")

RELAY_VERSION = "3.2"
CODENAME = "CTU"
BUILD = 61

ADMIN_PASSWORD = "admin123"  # 部署后修改
HTTP_PORT = 80
HTTP_THREADS = 128

DNS_BIND = "0.0.0.0"        # ICS 已移除,可直接绑全网卡
DNS_UPSTREAM = "223.5.5.5"
RELY_SERVICE = ""

COOKIE_USER = "relay_u"
COOKIE_DEV = "relay_d"
IPS_TTL = 7 * 24 * 3600

try:
    import subprocess as _sp
    _NOWIN = getattr(_sp, "CREATE_NO_WINDOW", 0)
except Exception:
    _NOWIN = 0

for _d in (APP_ROOT, DATA_ROOT, PLATFORM_DATA, DIR_LOG):
    os.makedirs(_d, exist_ok=True)


def app_data_dir(name):
    p = os.path.join(DATA_ROOT, name)
    os.makedirs(p, exist_ok=True)
    return p


# 出站连通白名单(诊断页展示;App 经 api.whitelist_add 注册)
outbound_whitelist = ["open.bigmodel.cn"]

# 探测域名(DNS 劫持触发 captive portal 检测)
PROBE_HOSTS = frozenset([
    "connectivitycheck.gstatic.com",
    "www.google.com",
    "connectivitycheck.android.com",
    "play.googleapis.com",
    "www.gstatic.cn",
    "dns.google",
    "captive.apple.com",
    "www.apple.com",
    "connect.rom.miui.com",
    "wifi.vivo.com.cn",
    "conn1.oppomobile.com",
    "connectivitycheck.platform.hicloud.com",
    "connectivitycheck.cloud.huawei.com.cn",
    "connectivitycheck.cbg-app.huawei.com.cn",
    "connectivitycheck.samsung.com",
    "connectivitycheck.samsung.com.cn",
    "samsung.com",
    "samsung.com.cn",
    "detectportal.firefox.com",
    "edge.microsoft.com",
    "www.msftconnecttest.com",
    "msftconnecttest.com",
    "www.baidu.com",
])

# anypath 识别网络探测路径的关键字
PROBE_MARKS = ("generate_204", "gen_204", "connecttest", "connectivitycheck",
               "captive", "hotspot-detect", "detectportal", "dns-test",
               "msftconnecttest", "networkdetect", "wifi_check", "wxcheck",
               "wifi.vivo", "rom.miui", "hicloud", "samsung")

# 直连网络默认 SSID/密码。
# SSID 必须以 "DIRECT-" 开头(Wi-Fi Alliance P2P GO 规范硬约束);
# 不合规的 SSID 会被 Windows 静默回退为 "DIRECT-xx-<计算机名>" 并重置随机密码。
# wfd.ssid() 会自动补全前缀,但默认值直接给合规格式。
WFD_SSID_DEFAULT = "DIRECT-73D7"
WFD_PASS_DEFAULT = "12345678"

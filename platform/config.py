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
BUILD = 62

ADMIN_PASSWORD = "admin123"        # 部署后修改
HTTP_PORT = 80
HTTP_THREADS = 128

# DNS 主监听地址。绝不可改回 0.0.0.0:
# 厂商 Pcap_DNSProxy 绑 0.0.0.0:53,通配对通配会投递竞争;
# 设计约定 = 127.0.0.1 主监听 + 逐地址实例(dns_server.sync_instances)。
DNS_BIND = "127.0.0.1"
DNS_UPSTREAM = "223.5.5.5"

RELY_SERVICE = ""   # DIRECT 承载服务名;留空自动识别 ExceedShareSoftAPDaemon / *SoftAP*

# ---- 网络冗余开关(管理页可实时改,存 db;此处为默认值) ----
KILL_DNS_PROXY = False   # L10:防火墙阻断厂商 DNS 代理(取证判定 pcap 截流后再开)
AUTO_NETTRACE = True     # L9:DIRECT 网络从无到有时自动抓包 30s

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
    "connectivitycheck.gstatic.com", "www.google.com",
    "connectivitycheck.android.com", "play.googleapis.com", "www.gstatic.cn",
    "dns.google", "captive.apple.com", "www.apple.com",
    "connect.rom.miui.com", "wifi.vivo.com.cn", "conn1.oppomobile.com",
    "connectivitycheck.platform.hicloud.com",
    "connectivitycheck.cloud.huawei.com.cn",
    "connectivitycheck.cbg-app.huawei.com.cn",
    "connectivitycheck.samsung.com", "connectivitycheck.samsung.com.cn",
    "samsung.com", "samsung.com.cn", "detectportal.firefox.com",
    "edge.microsoft.com", "www.msftconnecttest.com",
    "msftconnecttest.com", "www.baidu.com",
])

# anypath 识别网络探测路径的关键字
PROBE_MARKS = ("generate_204", "gen_204", "connecttest", "connectivitycheck",
               "captive", "hotspot-detect", "detectportal", "dns-test",
               "msftconnecttest", "networkdetect", "wifi_check", "wxcheck",
               "wifi.vivo", "rom.miui", "hicloud", "samsung")

# 说明:WFD_SSID_DEFAULT / WFD_PASS_DEFAULT 已移除。
# DIRECT-xx 网络由厂商常驻组件(ExceedShareSoftAPDaemon 等)创建,
# SSID/密码由厂商固件决定;Relay 从不创建 GO,只做 DNS/防火墙/weakhost 接管。

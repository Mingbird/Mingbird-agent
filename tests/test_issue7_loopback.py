# -*- coding: utf-8 -*-
"""issue #7(2026-11-17,Win11+代理):本地推理链路被系统代理拦截。

背景(写进测试防止回归):urllib 默认尊重系统代理/代理环境变量,且
proxy_bypass("127.0.0.1")=False(CPython 的 "<local>" 豁免只匹配不带点的主机名)
——开着 Clash/v2rayN 时,对 127.0.0.1:11434 的探测/模型列表/对话请求全被代理
拦下:Ollama 明明在跑仍被误报"未能自动启动",本地引擎整条链路断,而 curl/netstat
不经代理所以用户看到监听正常。修法=appconfig.local_open:回环 URL 一律绕过代理
直连,非回环(云端/自定义远程端点)保持 urllib 默认。"""
import http.server
import importlib.util
import os
import socket
import sys
import threading
import urllib.request

import pytest

# 用 conftest 已加载进 sys.modules 的同一 appconfig 实例(conftest 的确定性
# 护栏钉的就是它);importlib 单独加载会得到不受护栏约束的第二实例。
_here = os.path.dirname(__file__)
sys.path.insert(0, os.path.dirname(_here))
import appconfig


# ---- 回环判定 ----

def test_is_loopback_url_truth_table():
    assert appconfig.is_loopback_url("http://127.0.0.1:11434/api/tags")
    assert appconfig.is_loopback_url("http://localhost:11434/api/chat")
    assert appconfig.is_loopback_url("http://[::1]:11434/v1/models")   # IPv6 字面量
    assert appconfig.is_loopback_url("http://LOCALHOST:9931/v1")       # 大小写
    assert not appconfig.is_loopback_url("http://192.168.1.5:11434")
    assert not appconfig.is_loopback_url("https://api.openai.com/v1")
    assert not appconfig.is_loopback_url("not a url")


# ---- 决定性实验:同一回环地址,代理毒化环境下 urlopen 挂、local_open 通 ----

def test_local_open_bypasses_proxy(monkeypatch):
    """起真实回环 HTTP 服务;把 http_proxy/https_proxy 指到一个必然拒连的端口。
    裸 urlopen 必须失败(根因复现),local_open 必须成功(修复)。跨平台:拒连端口
    用一个已绑定但 backlog 关闭的 socket 地址,连接立即被拒。"""
    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # conftest 默认把门控钉成 False(套件确定性);本测试要真实分支,显式打开
        monkeypatch.setattr(appconfig, "_proxies_active", lambda: True)
        # no_proxy 是同一类机器态依赖(2026-11-28 实锤:本机 no_proxy 新增
        # localhost,127.0.0.1 后 proxy_bypass 回 True,裸 urlopen 绕开毒化代理,
        # "根因复现必须拒连"的断言翻车)。报告者的机器恰恰没有回环豁免——
        # 这里 delenv 钉回该前提,复现才与机器无关。
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        url = f"http://127.0.0.1:{port}/api/tags"
        # 毒化代理:绑一个端口且保持绑定不监听——连接必被拒(无监听者→RST),
        # 且端口被我们占住,全量套件下其他测试无法抢绑(曾出现 bind 后立即
        # close 的端口复用竞态:别的套件服务抢绑后 urlopen 成功→断言翻车)
        sink = socket.socket()
        sink.bind(("127.0.0.1", 0))
        sink_port = sink.getsockname()[1]
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{sink_port}")
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{sink_port}")
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{sink_port}")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{sink_port}")
        # 根因复现:裸 urllib 默认 handler 栈走代理 → 拒连(本机代理开着时用户
        # 看到的就是这个)。用 build_opener(构建时读 env 代理)而非全局 urlopen:
        # 全局入口会被套件内任何模块级状态污染波及(实测 flaky),opener 实例
        # 与全局状态隔离,复现的代码路径(ProxyHandler 尊重 env)不变。
        with pytest.raises(Exception):
            urllib.request.build_opener().open(url, timeout=5)
        # 修复:local_open 对回环绕过代理直连
        with appconfig.local_open(url, timeout=5) as r:
            assert r.status == 200 and b'"ok"' in r.read()
    finally:
        srv.shutdown()
        srv.server_close()
        try:
            sink.close()   # 保持绑定到断言结束再释放(防端口抢绑竞态)
        except Exception:
            pass


def test_local_open_non_loopback_keeps_default(monkeypatch):
    """非回环 URL 保持 urllib 默认(带代理环境时仍走代理=云端调用不受影响):
    用毒化代理断言 local_open 对外网地址同样失败(证明它没有全局禁代理)。"""
    sink = socket.socket()
    sink.bind(("127.0.0.1", 0))
    sink_port = sink.getsockname()[1]   # 保持绑定不监听(同上,防抢绑竞态)
    monkeypatch.setattr(appconfig, "_proxies_active", lambda: True)   # 验"有代理时"非回环仍走默认
    monkeypatch.delenv("no_proxy", raising=False)   # 钉掉机器态豁免(见上)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{sink_port}")
    try:
        with pytest.raises(Exception):
            appconfig.local_open("http://192.168.1.5:1/", timeout=3)
    finally:
        try:
            sink.close()
        except Exception:
            pass


# ---- 源钉:调用面收敛,防新增裸 urlopen 回潮 ----

def test_source_no_bare_loopback_urlopen_left():
    """ollama_agent 里裸 urlopen 只允许作为云端 opener 引用存在(云端按设计走代理);
    agent_gui 的探测点全部换用 local_open;端点框 Ollama 模式显示真实地址。
    v3.3.2:openai 兼容路径(云端+本地)的发送收编进 _think_send(opener 参数化,
    思考档位方言阶梯),字面 urlopen 调用点归零——云端 urlopen 只以函数引用
    出现,本地 openai 的 opener=appconfig.local_open(回环直连)。"""
    src = open(os.path.join(_here, "..", "ollama_agent.py"), encoding="utf-8").read()
    assert src.count("appconfig.local_open(") >= 11   # tags探测3+can_think1+openai探测1+chat5+ledger1
    assert src.count("_think_send(") == 3             # 1 def + 2 调用点(云端/本地 openai)
    # 云端 opener=裸 urlopen(唯一合法裸引用,v3.3.2 起为函数引用形态;
    # 流式改造后超时是表达式 900 if not stream else API_TIMEOUT_OPEN,勿钉死旧形状)
    assert 'cloud["base_url"], urllib.request.urlopen,' in src
    assert "appconfig.local_open, _timeout)" in src   # 本地 openai opener=回环直连
    # 字面裸调用点必须为零(全部走 _think_send/local_open)
    import re
    bare = [l for l in src.splitlines()
            if "urllib.request.urlopen(" in l and "appconfig" not in l
            and not l.strip().startswith("#")]
    assert len(bare) == 0, bare
    gsrc = open(os.path.join(_here, "..", "agent_gui.py"), encoding="utf-8").read()
    assert gsrc.count("appconfig.local_open(") >= 4    # refresh_models×2 + check_ollama×2
    assert "appconfig.ollama_host()))" in gsrc          # 端点框 Ollama 预填真实地址
    assert "(_cur_base or self.ENGINE_PRESETS[1][1])" not in gsrc   # LM Studio 1234 预填已废
    # 选"自定义 OpenAI 兼容"不得清空端点框(7f3c91e 回归钉:无条件 delete 曾把
    # 框清空,选自定义后须手输完整 URL)。Ollama 分支=delete 紧跟 if(带注释),
    # 自定义分支不出现 delete。
    _nl = chr(10)
    _ollama_branch = ('if eng.get() == "Ollama":' + _nl
                      + '                    # issue #7:选 Ollama 时端点框跟随真实 API 地址,不再残留' + _nl
                      + '                    # 上一个 OpenAI 兼容预设的端口(看着像"设置没保存")。' + _nl
                      + '                    base.delete(0, "end")')
    assert _ollama_branch in gsrc
    assert gsrc.count("自定义 OpenAI 兼容") >= 1 and "保留当前值" in gsrc

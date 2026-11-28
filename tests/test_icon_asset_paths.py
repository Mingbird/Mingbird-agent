# -*- coding: utf-8 -*-
"""安装版图标回归(2026-11-28 用户报告):PyInstaller 6 onedir 的 datas 全在
_internal(=sys._MEIPASS),而窗口图标(app.ico)与侧栏品牌图(app.png)此前只找
exe 目录——os.path.exists 静默失败,窗口图标回落 Tk 默认羽毛,品牌图回落 emoji。
与 issue #6(skills 恒 0,见 test_v215_skills_path.py)同根,是那次修复的漏网两处。
本文件锁三层:_data_file 解析行为、dist 产物实存、源码钉子。"""

import os
import sys

import pytest

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import agent_gui as G

_DIST_INTERNAL = os.path.join(_HERE, "dist", "LocalAgent", "_internal")
SRC_GUI = open(os.path.join(_HERE, "agent_gui.py"), encoding="utf-8").read()


# ================= ① _data_file 解析行为 =================

def test_frozen_prefers_meipass(tmp_path, monkeypatch):
    """打包运行:sys._MEIPASS(_internal)排第一,资产从 _internal 命中。"""
    ico = tmp_path / "app.ico"
    ico.write_bytes(b"fake-ico")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert G._data_file("app.ico") == str(ico)


def test_meipass_missing_file_falls_back(tmp_path, monkeypatch):
    """_MEIPASS 里没有该文件时回落 exe 目录——资产缺失也不抛、不静默丢路径。"""
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert G._data_file("app.png") == os.path.join(G.AGENT_DIR, "app.png")


def test_source_mode_uses_agent_dir(monkeypatch):
    """源码运行(无 _MEIPASS):行为与旧版一致,仍解析 AGENT_DIR。"""
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert G._data_file("app.png") == os.path.join(G.AGENT_DIR, "app.png")


# ================= ② dist 产物实存 =================

def test_icons_live_in_dist_internal_not_exe_root():
    """v3.1.12 产物布局实证:图标在 _internal,exe 根目录没有——修复前两处
    解析必失败(用户看到的羽毛笔图标 + 品牌图消失)。无本地构建时跳过。"""
    if not os.path.isdir(_DIST_INTERNAL):
        pytest.skip("no local PyInstaller build (dist/LocalAgent/_internal)")
    assert os.path.isfile(os.path.join(_DIST_INTERNAL, "app.ico"))
    assert os.path.isfile(os.path.join(_DIST_INTERNAL, "app.png"))
    assert not os.path.isfile(os.path.join(_HERE, "dist", "LocalAgent", "app.ico"))


def test_frozen_resolution_hits_real_dist(monkeypatch):
    """模拟安装版:_MEIPASS 指向真实 dist/_internal 时,图标路径必须命中。"""
    if not os.path.isdir(_DIST_INTERNAL):
        pytest.skip("no local PyInstaller build (dist/LocalAgent/_internal)")
    monkeypatch.setattr(sys, "_MEIPASS", _DIST_INTERNAL, raising=False)
    assert G._data_file("app.ico") == os.path.join(_DIST_INTERNAL, "app.ico")
    assert G._data_file("app.png") == os.path.join(_DIST_INTERNAL, "app.png")
    assert os.path.exists(G._data_file("app.ico"))


# ================= ③ 源码钉子 =================

def test_pin_icon_sites_use_data_file():
    """两处图标站点必须走 _data_file;防再有人写回 AGENT_DIR 单路径直拼。"""
    assert '_data_file("app.ico")' in SRC_GUI
    assert '_data_file("app.png")' in SRC_GUI
    seg = SRC_GUI.split("def _data_file")[1]
    assert 'os.path.join(AGENT_DIR, "app.ico")' not in seg
    assert 'os.path.join(AGENT_DIR, "app.png")' not in seg

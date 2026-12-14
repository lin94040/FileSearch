#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地文件搜索工具（客户端打包版）
- 本机：保留 打开 / 打开所在文件夹
- 局域网客户端：仅下载
  · 单文件：直接下载
  · 文件夹：后端递归列出清单，浏览器端逐个下载所有文件（含子文件夹），
              最后在客户端用 JSZip 打包成 zip（服务端不再打包）
- 设置项：搜索目录、局域网总开关、是否搜索隐藏文件、端口、每页显示条数
- 搜索历史，最多保存 10 条
- 表头点击排序（名称、大小、修改时间，升/降切换）
- 目录下拉筛选 + 指定目录搜索；结果分页，每页条数可配置，默认 8
- 指定目录后空关键词也列出该目录全部文件；全局空关键词不自动刷全部
- 分页栏：结果数量与页码信息同一行；支持输入页码「转到」跳转
"""
import json
import os
import sys
import time
import threading
import subprocess
import webbrowser
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

import urllib.parse


def send_file_headers(self, filename):
    ascii_name = filename.encode("ascii", "replace").decode("ascii")
    utf8_name = urllib.parse.quote(filename, encoding="utf-8")
    self.send_header("Content-Disposition",
                     f'attachment; filename="{ascii_name}"; filename*=utf-8\'\'{utf8_name}')


def _pick_config_path():
    """优先脚本目录；脚本目录不可写，放到用户家目录隐藏文件夹"""
    candidate_script = os.path.join(BASE_DIR, "config.json")
    home = os.path.expanduser("~")
    candidate_home = os.path.join(home, ".file_search_tool", "config.json")
    for p in (candidate_script, candidate_home):
        try:
            d = os.path.dirname(p)
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_test")
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
            return p
        except Exception:
            continue
    return candidate_script


CONFIG_PATH = _pick_config_path()

_home = os.path.expanduser("~")
DEFAULT_CONFIG = {
    "port": 8765,
    "allow_lan": False,
    "search_hidden": False,
    "page_size": 8,
    "dirs": [
        {"path": os.path.join(_home, "Desktop"), "lan_access": True},
        {"path": os.path.join(_home, "Documents"), "lan_access": True},
        {"path": os.path.join(_home, "Downloads"), "lan_access": True},
    ],
}

# 内存索引
_index_lock = threading.Lock()
_file_index = []


def is_hidden_file(path: str) -> bool:
    name = os.path.basename(path)
    if name.startswith("."):
        return True
    if sys.platform == "win32":
        try:
            import ctypes
            attrs = ctypes.windll.kernel32.GetFileAttributesW(path)
            if attrs == -1:
                return False
            return bool(attrs & 2)
        except Exception:
            pass
    return False


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                for k, v in DEFAULT_CONFIG.items():
                    cfg.setdefault(k, v)
                return cfg
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg):
    import shutil
    if os.path.exists(CONFIG_PATH):
        shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak")
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def rebuild_index(dir_path_list):
    global _file_index
    new_index = []
    skip_dirs = {"$RECYCLE.BIN", "System Volume Information", "node_modules", ".git", "AppData"}
    cfg = load_config()
    search_hidden = cfg.get("search_hidden", False)

    for d in dir_path_list:
        d = os.path.expandvars(os.path.expanduser(d))
        if not os.path.isdir(d):
            continue
        for root, subdirs, files in os.walk(d, topdown=True):
            keep_sub = []
            for s in subdirs:
                if s in skip_dirs:
                    continue
                full_sub = os.path.join(root, s)
                if not search_hidden and is_hidden_file(full_sub):
                    continue
                keep_sub.append(s)
            subdirs[:] = keep_sub

            try:
                if search_hidden or not is_hidden_file(root):
                    st = os.stat(root)
                    new_index.append({
                        "name": os.path.basename(root),
                        "path": root,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "is_dir": True,
                    })
            except (OSError, PermissionError):
                pass

            for name in files:
                full = os.path.join(root, name)
                if not search_hidden and is_hidden_file(full):
                    continue
                try:
                    st = os.stat(full)
                    new_index.append({
                        "name": name,
                        "path": full,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "is_dir": False,
                    })
                except (OSError, PermissionError):
                    pass
    with _index_lock:
        _file_index = new_index
    print(f"[索引] 已收录 {len(new_index)} 个项目，搜索隐藏文件：{search_hidden}")


def human_size(n):
    s = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if s < 1024:
            return f"{s:.1f} {unit}"
        s /= 1024
    return f"{s:.1f} PB"


def list_dir_recursive(root: str):
    cfg = load_config()
    search_hidden = cfg.get("search_hidden", False)
    skip_dirs = {"$RECYCLE.BIN", "System Volume Information", "node_modules", ".git", "AppData"}
    out = []
    for rel_root, subdirs, names in os.walk(root):
        subdirs[:] = [
            s for s in subdirs
            if s not in skip_dirs
            and (search_hidden or not is_hidden_file(os.path.join(rel_root, s)))
        ]
        for n in names:
            fp = os.path.join(rel_root, n)
            if not search_hidden and is_hidden_file(fp):
                continue
            try:
                size = os.path.getsize(fp)
            except OSError:
                continue
            out.append({
                "path": fp,
                "rel": os.path.relpath(fp, root),
                "name": n,
                "size": size,
            })
    return out


HTML_TPL = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>本地文件搜索</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: "Microsoft YaHei", sans-serif; background: #f5f6f8; color: #333; padding: 20px; }
.container { max-width: 1200px; margin: 0 auto; }
h1 { font-size: 22px; margin-bottom: 16px; }
.dir-filter-bar { display: flex; gap: 8px; margin-bottom: 12px; align-items: center; }
.dir-filter-bar select { padding: 9px 12px; font-size: 14px; border: 1px solid #d0d3d9; border-radius: 6px; background: #fff; max-width: 620px; }
.search-bar { display: flex; gap: 8px; margin-bottom: 16px; }
.search-input-wrap { position: relative; flex:1; }
.search-bar input { width:100%; padding: 10px 14px; font-size: 15px; border: 1px solid #d0d3d9; border-radius: 6px; }
.search-bar button, .dir-filter-bar button { padding: 10px 20px; background: #2563eb; color: #fff; border: none; border-radius: 6px; cursor: pointer; font-size: 14px; }
.search-bar button.sec { background: #6b7280; }
#search-history-drop {
    position:absolute;
    left:0;top:calc(100% + 4px);
    z-index:999;
    background:#fff;
    border:1px solid #d0d3d9;
    border-radius:6px;
    width:100%;
    box-shadow:0 2px 8px rgba(0,0,0,0.08);
    display:none;
}
.history-item { padding:9px 14px; cursor:pointer; font-size:14px; }
.history-item:hover { background:#f3f4f6; }
/* 两行截断样式 */
.two-line {
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    word-break: break-all;
}
table { width: 100%; background: #fff; border-radius: 6px; overflow: hidden; border-collapse: collapse; box-shadow: 0 1px 3px rgba(0,0,0,.06); }
th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid #eef0f3; font-size: 13px; vertical-align: top; }
th { background: #fafbfc; font-weight: 600; color: #666; }
.sort-header { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; user-select: none; }
.sort-icons { display: inline-flex; flex-direction: column; line-height: 1; font-size: 10px; color: #999; }
.sort-icons span { padding: 0 2px; }
.sort-header.active-asc .sort-up,
.sort-header.active-desc .sort-down { color: #2563eb; font-weight: bold; }
tr:hover { background: #f8fafc; }
td.path { color: #888; font-family: Consolas, monospace; font-size: 12px; }
.locate-btn { padding: 4px 8px; background: #16a34a; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; white-space: nowrap; margin-right: 4px; }
.open-btn { padding: 4px 8px; background: #2563eb; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; white-space: nowrap; }
.dl-btn { padding: 4px 10px; background: #f97316; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; white-space: nowrap; }
/* 结果数量 + 分页 同一行 */
.pagination-top { display: flex; gap: 8px; align-items: center; margin: 8px 0; justify-content: space-between; }
.pagination-top .page-count { font-size: 13px; color: #666; }
.pagination-top .page-ctrl { display: flex; gap: 8px; align-items: center; }
.pagination-top button { padding: 6px 14px; border: 1px solid #d0d3d9; background: #fff; border-radius: 4px; cursor: pointer; font-size: 13px; }
.pagination-top button:disabled { opacity: .4; cursor: not-allowed; }
.pagination-top .page-info { font-size: 13px; color: #666; }
.jump-input { width: 60px; padding: 5px 8px; border: 1px solid #d0d3d9; border-radius: 4px; font-size: 13px; text-align: center; }
.modal-bg { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.4); z-index: 100; justify-content: center; align-items: center; }
.modal-bg.show { display: flex; }
.modal { background: #fff; border-radius: 8px; padding: 24px; width: 640px; max-width: 92vw; max-height: 85vh; overflow: auto; }
.modal h2 { font-size: 18px; margin-bottom: 16px; }
.field { margin-bottom: 14px; }
.dir-row { display: flex; gap: 4px; margin-bottom: 8px; align-items: center; flex-wrap: nowrap; }
.dir-row input.path-input { flex: 1; padding: 6px 10px; border: 1px solid #d0d3d9; border-radius: 4px; font-size: 13px; font-family: Consolas, monospace; min-width: 180px; }
.dir-row button { padding: 6px 10px; background: #ef4444; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; }
.dir-row button.browse { background: #0ea5e9; }
.add-dir { padding: 6px 12px; background: #2563eb; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 13px; }
.switch-row { display: flex; align-items: center; gap: 8px; margin: 14px 0; }
.switch-row input[type=checkbox] { width: 18px; height: 18px; }
.switch-row label { margin: 0 !important; }
.port-input, .pagesize-input { padding: 6px 10px; border: 1px solid #d0d3d9; border-radius: 4px; width: 120px; }
.modal-actions { display: flex; gap: 8px; justify-content: flex-end; margin-top: 20px; }
.modal-actions button { padding: 8px 16px; border: none; border-radius: 4px; cursor: pointer; font-size: 14px; }
.save { background: #2563eb; color: #fff; }
.cancel { background: #e5e7eb; color: #333; }
.hint { font-size: 12px; color: #888; margin-top: 8px; line-height: 1.6; }
.count { font-size: 13px; color: #666; margin: 8px 0; }
.empty { color: #aaa; text-align: center; padding: 30px; }
</style>
</head>
<body>
<div class="container">
  <h1>本地文件搜索</h1>
  <div class="dir-filter-bar">
    <select id="dirFilter"></select>
    <button onclick="doSearch()">指定目录搜索</button>
  </div>
  <div class="search-bar">
    <div class="search-input-wrap">
      <input id="q" placeholder="输入文件名关键词，回车搜索…" autofocus>
      <div id="search-history-drop"></div>
    </div>
    <button onclick="doSearch()">搜索</button>
    {SETTING_BTN}
  </div>
  <div class="count" id="status" style="color:#2563eb;"></div>
  <!-- 结果数量 + 分页 同一行，数量在左，翻页/转到在右 -->
  <div class="pagination-top" id="paginationTop">
    <span class="page-count" id="count"></span>
    <div class="page-ctrl" id="pageCtrl" style="display:none;"></div>
  </div>
  <table>
    <thead>
      <tr>
        <th style="width:25%">
          <span class="sort-header" data-key="name">
            名称
            <span class="sort-icons"><span class="sort-up">▲</span><span class="sort-down">▼</span></span>
          </span>
        </th>
        <th style="width:8%">
          <span class="sort-header" data-key="size">
            大小
            <span class="sort-icons"><span class="sort-up">▲</span><span class="sort-down">▼</span></span>
          </span>
        </th>
        <th style="width:14%">
          <span class="sort-header" data-key="mtime">
            修改时间
            <span class="sort-icons"><span class="sort-up">▲</span><span class="sort-down">▼</span></span>
          </span>
        </th>
        <th>所在位置</th>
        <th style="width:16%">操作</th>
      </tr>
    </thead>
    <tbody id="tbody"><tr><td colspan="5" class="empty">输入关键词，点击搜索</td></tr></tbody>
  </table>
</div>

{SETTING_MODAL}

<script src="/static/jszip.min.js"
  onerror="this.onerror=null;var s=document.createElement('script');s.src='https://cdnjs.cloudflare.com/ajax/libs/jszip/3.10.1/jszip.min.js';document.head.appendChild(s);"></script>
<script>
const HISTORY_KEY = "fileSearchHistory";
const MAX_HISTORY = 10;
const inputEl = document.getElementById("q");
const dropEl = document.getElementById("search-history-drop");
const dirFilterEl = document.getElementById("dirFilter");

let currentSortKey = null;
let currentSortOrder = "asc";
let _lastResults = [];
let currentPage = 1;
let dirs = [];
let isLanClient = false;
let PAGE_SIZE = 8;

function getHistory() {
  const raw = localStorage.getItem(HISTORY_KEY);
  return raw ? JSON.parse(raw) : [];
}
function saveHistory(word) {
  const w = word.trim();
  if (!w) return;
  let list = getHistory();
  list = list.filter(item => item !== w);
  list.unshift(w);
  if (list.length > MAX_HISTORY) list.pop();
  localStorage.setItem(HISTORY_KEY, JSON.stringify(list));
}
function renderHistoryDrop() {
  const history = getHistory();
  if (!history.length) { dropEl.style.display = "none"; return; }
  dropEl.innerHTML = history.map(text => `<div class="history-item">${text}</div>`).join("");
  dropEl.style.display = "block";
  dropEl.querySelectorAll(".history-item").forEach(el => {
    el.onclick = () => {
      inputEl.value = el.innerText;
      dropEl.style.display = "none";
      doSearch();
    }
  })
}

function renderDirFilter() {
  const sel = dirFilterEl;
  const prev = sel.value;
  sel.innerHTML = '<option value="">全部目录</option>';
  dirs.forEach((d, i) => {
    const opt = document.createElement("option");
    opt.value = i;
    opt.textContent = d.path || "(未设置路径)";
    sel.appendChild(opt);
  });
  if (prev !== "" && prev < sel.options.length) sel.value = prev;
}

function setActiveSort(key) {
  document.querySelectorAll(".sort-header").forEach(el => {
    el.classList.remove("active-asc", "active-desc");
    if (el.dataset.key === key) {
      el.classList.add(currentSortOrder === "asc" ? "active-asc" : "active-desc");
    }
  });
}

function applySort(results) {
  if (!currentSortKey) return results;
  return [...results].sort((a, b) => {
    let va, vb;
    if (currentSortKey === "name") {
      va = (a.name || "").toLowerCase();
      vb = (b.name || "").toLowerCase();
      return currentSortOrder === "asc" ? va.localeCompare(vb) : vb.localeCompare(va);
    }
    if (currentSortKey === "size") {
      va = Number(a.size) || 0;
      vb = Number(b.size) || 0;
      return currentSortOrder === "asc" ? va - vb : vb - va;
    }
    if (currentSortKey === "mtime") {
      va = Number(a.mtime) || 0;
      vb = Number(b.mtime) || 0;
      return currentSortOrder === "asc" ? va - vb : vb - va;
    }
    return 0;
  });
}

function renderPaginationTop(total, page) {
  const countEl = document.getElementById("count");
  const ctrlEl = document.getElementById("pageCtrl");
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  if (total === 0) {
    countEl.textContent = "";
    ctrlEl.style.display = "none";
    ctrlEl.innerHTML = "";
    return;
  }
  countEl.textContent = `共 ${total} 个结果`;
  ctrlEl.style.display = "flex";
  let html = "";
  html += `<button id="prevPage" ${page <= 1 ? "disabled" : ""}>上一页</button>`;
  html += `<span class="page-info">第 ${page} / ${totalPages} 页</span>`;
  html += `<input type="number" class="jump-input" id="jumpPage" min="1" max="${totalPages}" value="${page}">`;
  html += `<button id="jumpBtn">转到</button>`;
  html += `<button id="nextPage" ${page >= totalPages ? "disabled" : ""}>下一页</button>`;
  ctrlEl.innerHTML = html;

  document.getElementById("prevPage").onclick = () => {
    if (currentPage > 1) { currentPage--; renderResults(applySort(_lastResults)); }
  };
  document.getElementById("nextPage").onclick = () => {
    if (currentPage < totalPages) { currentPage++; renderResults(applySort(_lastResults)); }
  };
  document.getElementById("jumpBtn").onclick = () => jumpTo(totalPages);
  document.getElementById("jumpPage").onkeydown = (e) => { if (e.key === "Enter") jumpTo(totalPages); };
}

function jumpTo(totalPages) {
  const val = parseInt(document.getElementById("jumpPage").value);
  if (Number.isInteger(val) && val >= 1 && val <= totalPages) {
    currentPage = val;
    renderResults(applySort(_lastResults));
  } else {
    alert(`请输入 1 ~ ${totalPages} 之间的页码`);
  }
}

function renderResults(results) {
  const tb = document.getElementById('tbody');
  if (!results.length) {
    tb.innerHTML = '<tr><td colspan="5" class="empty">没有匹配的文件/文件夹</td></tr>';
    renderPaginationTop(0, 1);
    return;
  }
  const totalPages = Math.max(1, Math.ceil(results.length / PAGE_SIZE));
  if (currentPage > totalPages) currentPage = totalPages;
  const start = (currentPage - 1) * PAGE_SIZE;
  const pageItems = results.slice(start, start + PAGE_SIZE);

  tb.innerHTML = '';
  pageItems.forEach(f => {
    const tr = document.createElement('tr');
    const tdName = document.createElement('td');
    const nameHtml = f.is_dir ? `<strong class="two-line">${f.name}</strong>` : `<span class="two-line">${f.name}</span>`;
    tdName.innerHTML = nameHtml;

    const tdSize = document.createElement('td'); tdSize.textContent = f.size_h;
    const tdTime = document.createElement('td'); tdTime.textContent = f.mtime_h;

    const tdPath = document.createElement('td');
    tdPath.className = 'path';
    tdPath.innerHTML = `<span class="two-line">${f.path}</span>`;

    const tdAct = document.createElement('td');

    if(isLanClient){
      const dlBtn = document.createElement('button');
      dlBtn.className = 'dl-btn';
      dlBtn.textContent = '下载';
      dlBtn.onclick = () => downloadItem(f.path, f.is_dir, f.name);
      tdAct.appendChild(dlBtn);
    }else{
      // 本机：文件与文件夹统一两个按钮，布局一致，翻页不抖动
      const btnLocate = document.createElement('button');
      btnLocate.className = 'locate-btn';
      btnLocate.textContent = '打开所在位置';
      btnLocate.onclick = () => locate(f.path);

      const btnOpen = document.createElement('button');
      btnOpen.className = 'open-btn';
      btnOpen.textContent = f.is_dir ? '打开' : '打开文件';
      btnOpen.onclick = () => openItem(f.path, f.is_dir);

      tdAct.appendChild(btnLocate);
      tdAct.appendChild(btnOpen);
    }
    tr.appendChild(tdName);
    tr.appendChild(tdSize);
    tr.appendChild(tdTime);
    tr.appendChild(tdPath);
    tr.appendChild(tdAct);
    tb.appendChild(tr);
  });
  renderPaginationTop(results.length, currentPage);
}

async function loadConfig(){
  const r = await fetch('/api/config');
  const c = await r.json();
  dirs = [];
  (c.dirs || []).forEach(item=>{
    if(typeof item === 'string'){
      let s = item.trim();
      try{
        s = s.replace(/'/g, '"');
        const obj = JSON.parse(s);
        dirs.push({path: obj.path ?? "", lan_access: !!obj.lan_access});
      }catch(e){
        dirs.push({path: item, lan_access:true});
      }
    }else if(item && typeof item === 'object'){
      dirs.push({path: item.path ?? "", lan_access: !!item.lan_access});
    }
  });
  const allowLanEl = document.getElementById('allowLan');
  const searchHiddenEl = document.getElementById('searchHidden');
  const portEl = document.getElementById('port');
  const pageSizeEl = document.getElementById('pageSize');
  if(allowLanEl) allowLanEl.checked = !!c.allow_lan;
  if(searchHiddenEl) searchHiddenEl.checked = !!c.search_hidden;
  if(portEl) portEl.value = c.port || 8765;
  PAGE_SIZE = Math.max(1, parseInt(c.page_size) || 8);
  if(pageSizeEl) pageSizeEl.value = PAGE_SIZE;
  renderDirFilter();
  renderDirs();
}

function renderDirs(){
  const box = document.getElementById('dirList');
  if(!box) return;
  box.innerHTML = '';
  dirs.forEach((d,i)=>{
    const row = document.createElement('div');
    row.className = 'dir-row';
    const inp = document.createElement('input');
    inp.className = 'path-input';
    inp.value = d.path ?? "";
    inp.oninput = () => d.path = inp.value;

    const ckLan = document.createElement('input');
    ckLan.type = 'checkbox';
    ckLan.checked = !!d.lan_access;
    ckLan.onchange = () => d.lan_access = ckLan.checked;
    const labelCk = document.createElement('label');
    labelCk.textContent = '允许局域网访问';

    const btnPick = document.createElement('button');
    btnPick.className = 'browse';
    btnPick.textContent = '浏览…';
    btnPick.onclick = async () => {
      btnPick.disabled = true;
      try {
        const r = await fetch('/api/pickdir');
        const j = await r.json();
        if (j.ok && j.path) { inp.value = j.path; d.path = j.path; }
      } finally { btnPick.disabled = false; }
    };
    const btnDel = document.createElement('button');
    btnDel.textContent = '删除';
    btnDel.onclick = () => { dirs.splice(i,1); renderDirs(); };

    row.appendChild(inp);
    row.appendChild(ckLan);
    row.appendChild(labelCk);
    row.appendChild(btnPick);
    row.appendChild(btnDel);
    box.appendChild(row);
  });
}

function addDirRow(){ dirs.push({path:'', lan_access:false}); renderDirs(); }

function openSettings(){ loadConfig().then(()=>document.getElementById('modalBg').classList.add('show')); }
function closeSettings(){ document.getElementById('modalBg').classList.remove('show'); }

async function saveSettings() {
  const saveDirs = dirs
    .map(item => ({path: String(item.path ?? "").trim(), lan_access: !!item.lan_access}))
    .filter(item => item.path !== "");
  const ps = parseInt(document.getElementById("pageSize").value);
  const payload = {
    dirs: saveDirs,
    allow_lan: document.getElementById("allowLan").checked,
    search_hidden: document.getElementById("searchHidden").checked,
    port: document.getElementById("port").value,
    page_size: Number.isInteger(ps) && ps >= 1 ? ps : 8
  };
  const res = await fetch("/api/config", {
    method: "POST",
    headers: {"Content-Type":"application/json"},
    body: JSON.stringify(payload)
  });
  if (res.ok) {
    alert("保存成功，正在重建索引");
    await loadConfig();
    currentPage = 1;
    renderResults(applySort(_lastResults));
  } else alert("保存失败");
}

async function doSearch(){
  const q = document.getElementById('q').value.trim();
  saveHistory(q);
  const selIdx = dirFilterEl.value;
  const dirPath = selIdx === "" ? "" : (dirs[Number(selIdx)]?.path || "");
  const params = new URLSearchParams({ q });
  if (dirPath) params.set("dir", dirPath);
  const r = await fetch('/api/search?' + params.toString());
  const d = await r.json();
  isLanClient = !!d.is_lan_client;
  currentPage = 1;
  document.getElementById('status').textContent = '';
  _lastResults = d.results || [];
  renderResults(applySort(_lastResults));
}

document.querySelectorAll(".sort-header").forEach(header => {
  header.addEventListener("click", () => {
    const key = header.dataset.key;
    if (currentSortKey === key) {
      currentSortOrder = currentSortOrder === "asc" ? "desc" : "asc";
    } else {
      currentSortKey = key;
      currentSortOrder = "asc";
    }
    currentPage = 1; // ✅ 排序后跳到第 1 页
    setActiveSort(currentSortKey);
    renderResults(applySort(_lastResults));
  });
});

function setStatus(msg){ document.getElementById('status').textContent = msg; }

function downloadItem(path, isDir, name){
  if(isDir){
    const tip = `确定下载文件夹「${name}」？\n将逐个下载其中全部文件（含子文件夹），并在本机打包为 zip。`;
    if(!confirm(tip)) return;
    downloadFolder(path, name);
  }else{
    if(!confirm(`确定下载文件：${name}？`)) return;
    const url = `/api/download?path=${encodeURIComponent(path)}`;
    const a = document.createElement('a');
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }
}

async function downloadFolder(path, name){
  if(typeof JSZip === 'undefined'){
    alert('打包组件加载失败（JSZip 未就绪），请检查网络后刷新重试。');
    return;
  }
  setStatus('正在读取目录清单…');
  let d;
  try{
    const r = await fetch('/api/listing?path=' + encodeURIComponent(path));
    d = await r.json();
  }catch(e){
    setStatus('');
    alert('读取目录清单失败：' + e);
    return;
  }
  if(!d.ok){ setStatus(''); alert(d.error || '读取目录清单失败'); return; }

  const files = d.files || [];
  if(!files.length){ setStatus(''); alert('该文件夹为空，无需打包。'); return; }

  const zip = new JSZip();
  const failed = [];
  const total = files.length;
  const CONCURRENCY = 4;
  let idx = 0, done = 0;

  async function worker(){
    while(idx < files.length){
      const f = files[idx++];
      try{
        const fr = await fetch('/api/download?path=' + encodeURIComponent(f.path));
        if(!fr.ok) throw new Error('HTTP ' + fr.status);
        const blob = await fr.blob();
        zip.file(f.rel, blob);
      }catch(e){
        failed.push(f.rel);
      }
      done++;
      setStatus(`打包中 ${done}/${total}${failed.length ? `，失败 ${failed.length}` : ''}…`);
    }
  }
  await Promise.all(Array.from({length: CONCURRENCY}, worker));

  setStatus('正在生成压缩包…');
  try{
    const content = await zip.generateAsync({type:'blob'});
    saveBlob(content, name + '.zip');
  }catch(e){
    setStatus('');
    alert('生成压缩包失败：' + e);
    return;
  }
  setStatus('');
  if(failed.length){
    alert(`打包完成，但有 ${failed.length} 个文件下载失败：\n` + failed.slice(0, 20).join('\n'));
  }
}

function saveBlob(blob, filename){
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

async function openItem(p, isDir){
  await fetch('/api/open', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path:p, is_dir: isDir})});
}
async function locate(p){
  await fetch('/api/locate', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({path:p})});
}

inputEl.onclick = (e) => {
  e.stopPropagation();
  renderHistoryDrop();
};
document.onclick = () => { dropEl.style.display = "none"; };
inputEl.addEventListener('keydown', e=>{ if(e.key==='Enter') doSearch(); });
loadConfig();
</script>
</body>
</html>
"""

SETTING_MODAL_HTML = r"""
<div class="modal-bg" id="modalBg">
  <div class="modal">
    <h2>搜索设置</h2>
    <div class="field">
      <label>搜索目录</label>
      <div id="dirList"></div>
      <div style="margin-top:6px;"><button class="add-dir" onclick="addDirRow()">+ 添加一行目录</button></div>
    </div>
    <div class="switch-row">
      <input type="checkbox" id="allowLan">
      <label for="allowLan">✅ 全局总开关：允许局域网其他电脑访问本机服务</label>
    </div>
    <div class="switch-row">
      <input type="checkbox" id="searchHidden">
      <label for="searchHidden">🔍 搜索隐藏文件（desktop.ini、.开头文件等）</label>
    </div>
    <div class="field">
      <label>端口号</label>
      <input id="port" class="port-input" value="8765">
    </div>
    <div class="field">
      <label>每页显示条数</label>
      <input id="pageSize" class="pagesize-input" type="number" min="1" max="100" value="12">
    </div>
    <div class="hint">提示：修改端口、局域网开关需重启程序；目录、隐藏文件、每页条数保存后即时生效。局域网客户端下载文件夹时，由浏览器逐个拉取文件并在本地打包为 zip。</div>
    <div class="modal-actions">
      <button class="cancel" onclick="closeSettings()">取消</button>
      <button class="save" onclick="saveSettings()">保存</button>
    </div>
  </div>
</div>
"""

SETTING_BTN_HTML = r'<button class="sec" onclick="openSettings()">设置</button>'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _is_local_access(self):
        client_ip = self.client_address[0]
        return client_ip in ("127.0.0.1", "::1")

    def _check_global_lan_permit(self):
        cfg = load_config()
        if cfg["allow_lan"] is False and not self._is_local_access():
            self._send_json({"ok": False, "error": "全局禁止局域网访问"}, 403)
            return False
        return True

    def _path_allowed(self, path: str):
        cfg = load_config()
        fp = os.path.normpath(os.path.expandvars(os.path.expanduser(path)))
        is_local = self._is_local_access()
        for d in cfg["dirs"]:
            dpath = os.path.normpath(os.path.expandvars(os.path.expanduser(d["path"])))
            try:
                if os.path.commonpath([dpath, fp]).lower() == dpath.lower():
                    if is_local or d.get("lan_access", False):
                        return True
            except ValueError:
                continue
        return False

    def _send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html):
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._check_global_lan_permit():
            return
        u = urlparse(self.path)

        if u.path == "/":
            if self._is_local_access():
                final_html = HTML_TPL.replace("{SETTING_BTN}", SETTING_BTN_HTML).replace("{SETTING_MODAL}", SETTING_MODAL_HTML)
            else:
                final_html = HTML_TPL.replace("{SETTING_BTN}", "").replace("{SETTING_MODAL}", "")
            self._send_html(final_html)

        elif u.path == "/static/jszip.min.js":
            jszip_path = os.path.join(BASE_DIR, "jszip.min.js")
            try:
                with open(jszip_path, "rb") as f:
                    data = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.write(data)
            except OSError:
                self.send_error(404)

        elif u.path == "/api/config":
            cfg = load_config()
            self._send_json({
                "port": cfg["port"],
                "allow_lan": cfg["allow_lan"],
                "search_hidden": cfg["search_hidden"],
                "page_size": cfg.get("page_size", 8),
                "dirs": cfg["dirs"],
            })

        elif u.path == "/api/pickdir":
            if not self._is_local_access():
                return self._send_json({"ok": False, "error": "无权限"}, 403)
            try:
                path = None
                if sys.platform == "win32":
                    ps = (
                        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8;"
                        "Add-Type -AssemblyName System.Windows.Forms;"
                        "$parent = New-Object System.Windows.Forms.Form;"
                        "$parent.TopMost = $true;"
                        "$parent.ShowInTaskbar = $false;"
                        "$parent.WindowState = 'Minimized';"
                        "$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
                        "$f.Description = '选择要加入搜索的目录';"
                        "if ($f.ShowDialog($parent) -eq 'OK') { Write-Output $f.SelectedPath };"
                        "$parent.Dispose()"
                    )
                    r = subprocess.run(
                        ["powershell", "-NoProfile", "-STA", "-Command", ps],
                        capture_output=True, timeout=300,
                    )
                    path = r.stdout.decode("utf-8", errors="ignore").strip()
                else:
                    path = ""
                self._send_json({"ok": bool(path), "path": path})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)

        elif u.path == "/api/search":
            qs = parse_qs(u.query)
            q = qs.get("q", [""])[0].strip().lower()
            dir_filter = qs.get("dir", [""])[0].strip()

            with _index_lock:
                idx = list(_file_index)
                if dir_filter:
                    dpath = os.path.normpath(os.path.expandvars(os.path.expanduser(dir_filter)))
                    idx = [
                        f for f in idx
                        if os.path.normpath(f["path"]).lower().startswith(dpath.lower())
                    ]
                if not q:
                    # 指定目录：空关键词列出该目录全部；全局空关键词：返回空，不自动刷全部
                    results = idx[:] if dir_filter else []
                else:
                    results = [f for f in idx if q in f["name"].lower()]

            if not self._is_local_access():
                cfg = load_config()
                allowed_paths = [
                    os.path.normpath(os.path.expandvars(os.path.expanduser(d["path"])))
                    for d in cfg["dirs"] if d.get("lan_access")
                ]
                filtered = []
                for item in results:
                    fp = os.path.normpath(item["path"])
                    ok = False
                    for ap in allowed_paths:
                        try:
                            if os.path.commonpath([ap, fp]).lower() == ap.lower():
                                ok = True
                                break
                        except Exception:
                            continue
                    if ok:
                        filtered.append(item)
                results = filtered
            for r in results:
                r["size_h"] = human_size(r["size"])
                r["mtime_h"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["mtime"]))
            self._send_json({"count": len(results), "results": results, "is_lan_client": not self._is_local_access()})

        elif u.path == "/api/listing":
            qs = parse_qs(u.query)
            path = qs.get("path", [""])[0]
            real_path = os.path.normpath(os.path.expandvars(os.path.expanduser(path)))
            if not self._path_allowed(real_path):
                return self._send_json({"ok": False, "error": "路径不在允许范围"}, 403)
            if not os.path.isdir(real_path):
                return self._send_json({"ok": False, "error": "目录不存在"}, 400)
            try:
                files = list_dir_recursive(real_path)
                self._send_json({"ok": True, "root": real_path, "files": files})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)

        elif u.path == "/api/download":
            qs = parse_qs(u.query)
            path = qs.get("path", [""])[0]
            real_path = os.path.normpath(os.path.expandvars(os.path.expanduser(path)))
            if not self._path_allowed(real_path):
                return self.send_error(403)
            if not os.path.isfile(real_path):
                return self.send_error(404, "文件不存在或不是文件")
            try:
                with open(real_path, "rb") as f:
                    file_data = f.read()
                    fn = os.path.basename(real_path)
                    encoded_name = quote(fn, encoding="utf-8")
                    disp = f"attachment; filename=\"{fn}\"; filename*=utf-8''{encoded_name}"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", disp)
                    self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                    self.send_header("Content-Length", str(len(file_data)))
                    self.end_headers()
                    self.wfile.write(file_data)
            except BrokenPipeError:
                print("client closed during download")
            except Exception as e:
                print("download error:", e)
                self.send_error(500)

        else:
            self.send_error(404)

    def do_POST(self):
        if not self._check_global_lan_permit():
            return
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            data = json.loads(body)
        except Exception:
            return self._send_json({"error": "bad json"}, 400)

        if u.path == "/api/config":
            if not self._is_local_access():
                return self._send_json({"ok": False, "error": "仅本机可修改配置"}, 403)
            cfg = load_config()
            if "dirs" in data:
                new_dirs = []
                for item in data["dirs"]:
                    if isinstance(item, dict):
                        p = str(item.get("path", "")).strip()
                        if p:
                            new_dirs.append({"path": p, "lan_access": bool(item.get("lan_access", True))})
                    else:
                        p = str(item).strip()
                        if p:
                            new_dirs.append({"path": p, "lan_access": True})
                cfg["dirs"] = new_dirs
            if "allow_lan" in data:
                cfg["allow_lan"] = bool(data["allow_lan"])
            if "search_hidden" in data:
                cfg["search_hidden"] = bool(data["search_hidden"])
            if "port" in data:
                try:
                    cfg["port"] = int(data["port"])
                except Exception:
                    pass
            if "page_size" in data:
                try:
                    ps = int(data["page_size"])
                    cfg["page_size"] = ps if ps >= 1 else 8
                except Exception:
                    cfg["page_size"] = 8
            save_config(cfg)
            threading.Thread(target=rebuild_index, args=([x["path"] for x in cfg["dirs"]],), daemon=True).start()
            self._send_json({"ok": True, "note": "配置已保存，正在重建索引"})

        elif u.path == "/api/locate":
            real_path = os.path.normpath(data.get("path", ""))
            if not self._is_local_access() or not self._path_allowed(real_path):
                return self._send_json({"ok": False, "error": "不允许"}, 400)
            if not os.path.exists(real_path):
                return self._send_json({"ok": False, "error": "不存在"}, 400)
            try:
                if sys.platform == "win32":
                    subprocess.Popen(f'explorer.exe /select,"{real_path}"', shell=True)
                else:
                    subprocess.Popen(["xdg-open", os.path.dirname(real_path)])
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)

        elif u.path == "/api/open":
            real_path = os.path.normpath(data.get("path", ""))
            is_dir = data.get("is_dir", False)
            if not self._is_local_access() or not self._path_allowed(real_path):
                return self._send_json({"ok": False, "error": "不允许"}, 400)
            if not os.path.exists(real_path):
                return self._send_json({"ok": False, "error": "不存在"}, 400)
            try:
                if sys.platform == "win32":
                    if is_dir:
                        subprocess.Popen(f'explorer.exe "{real_path}"', shell=True)
                    else:
                        subprocess.Popen(["start", "", real_path], shell=True)
                else:
                    subprocess.Popen(["xdg-open", real_path])
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)

        else:
            self.send_error(404)


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def main():
    cfg = load_config()
    print("=" * 50)
    print("  本地文件搜索工具（客户端打包版）")
    print("=" * 50)
    print(f"[配置文件路径] {CONFIG_PATH}")
    print("正在建立索引…")
    rebuild_index([x["path"] for x in cfg["dirs"]])
    host = "0.0.0.0" if cfg["allow_lan"] else "127.0.0.1"
    port = cfg["port"]
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        print(f"[错误] 端口 {port} 启动失败：{e}")
        print("换端口或删除 config.json 重试。")
        input("按回车退出…")
        return
    print(f"\n本机访问: http://127.0.0.1:{port}/")
    if cfg["allow_lan"]:
        ip = get_lan_ip()
        if ip:
            print(f"局域网访问: http://{ip}:{port}/ 【局域网客户端仅下载，文件夹本地打包】")
    else:
        print("🔒 局域网关闭，仅本机访问")
    print("\n按 Ctrl+C 退出。")
    threading.Timer(0.8, lambda: webbrowser.open(f"http://127.0.0.1:{port}/")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")


if __name__ == "__main__":
    main()

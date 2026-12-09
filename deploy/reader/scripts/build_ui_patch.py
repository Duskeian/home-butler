import argparse
import html
import json
import os
import pathlib
import re
import shlex
import subprocess
import zipfile

DEFAULT_UI_VERSION = "20261208-v5"
_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9._:/@-]+$")
_SAFE_SSH_RE = re.compile(r"^[A-Za-z0-9._@-]+$")

css = r"""<style id="reader-pro-ui-css">
:root,
html[data-ui-theme="apple"] {
  --ui-bg: #FFFFFF;
  --ui-side: #F5F5F7;
  --ui-card: #FFFFFF;
  --ui-text: #1D1D1F;
  --ui-muted: #6E6E73;
  --ui-accent: #007AFF;
  --ui-border: rgba(0, 0, 0, 0.08);
  --ui-input: #FFFFFF;
  --ui-shadow: 0 2px 10px rgba(0, 0, 0, 0.05);
}
html[data-ui-theme="weread"] {
  --ui-bg: #FFFFFF;
  --ui-side: #F7F8FA;
  --ui-card: #FFFFFF;
  --ui-text: #212832;
  --ui-muted: #717882;
  --ui-accent: #1B88EE;
  --ui-border: rgba(0, 0, 0, 0.06);
  --ui-input: #F0F2F5;
  --ui-shadow: 0 2px 12px rgba(27, 136, 238, 0.06);
}
html[data-ui-theme="parchment"] {
  --ui-bg: #F4ECD8;
  --ui-side: #EAE0C8;
  --ui-card: #FAF5E8;
  --ui-text: #3B2E1E;
  --ui-muted: #7C6B53;
  --ui-accent: #B5651D;
  --ui-border: rgba(92, 69, 39, 0.16);
  --ui-input: #FAF5E8;
  --ui-shadow: 0 2px 10px rgba(59, 46, 30, 0.07);
}
html[data-ui-theme="sage"] {
  --ui-bg: #E7F2E8;
  --ui-side: #DAE9DC;
  --ui-card: #F2F9F3;
  --ui-text: #1E3524;
  --ui-muted: #55735D;
  --ui-accent: #2E8B57;
  --ui-border: rgba(30, 53, 36, 0.12);
  --ui-input: #F2F9F3;
  --ui-shadow: 0 2px 10px rgba(30, 53, 36, 0.06);
}
html[data-ui-theme="midnight"] {
  --ui-bg: #121418;
  --ui-side: #1A1D24;
  --ui-card: #20242E;
  --ui-text: #E6EAF2;
  --ui-muted: #949EB2;
  --ui-accent: #5B9BFF;
  --ui-border: rgba(255, 255, 255, 0.10);
  --ui-input: #252A36;
  --ui-shadow: 0 4px 16px rgba(0, 0, 0, 0.35);
}

html[data-ui-theme] .index-wrapper {
  background-color: var(--ui-bg) !important;
  color: var(--ui-text) !important;
  transition: background-color 0.2s ease, color 0.2s ease;
}
html[data-ui-theme] .index-wrapper .navigation-wrapper {
  background-color: var(--ui-side) !important;
  border-right: 1px solid var(--ui-border) !important;
  color: var(--ui-text) !important;
}
html[data-ui-theme] .index-wrapper .navigation-title,
html[data-ui-theme] .index-wrapper .shelf-wrapper,
html[data-ui-theme] .index-wrapper .shelf-title,
html[data-ui-theme] .index-wrapper .book-name {
  color: var(--ui-text) !important;
}
html[data-ui-theme] .index-wrapper .navigation-sub-title,
html[data-ui-theme] .index-wrapper .recent-title,
html[data-ui-theme] .index-wrapper .setting-title,
html[data-ui-theme] .index-wrapper .book-author,
html[data-ui-theme] .index-wrapper .book-dur {
  color: var(--ui-muted) !important;
}
html[data-ui-theme] .index-wrapper .shelf-wrapper {
  background-color: var(--ui-bg) !important;
}
html[data-ui-theme] .index-wrapper .book-item,
html[data-ui-theme] .index-wrapper .books-wrapper .book {
  background-color: var(--ui-card) !important;
  border: 1px solid var(--ui-border) !important;
  border-radius: 12px !important;
  box-shadow: var(--ui-shadow) !important;
}
html[data-ui-theme] .index-wrapper .el-input__inner {
  background-color: var(--ui-input) !important;
  color: var(--ui-text) !important;
  border-color: var(--ui-border) !important;
  border-radius: 999px !important;
}
html[data-ui-theme] .index-wrapper .el-button {
  border-radius: 10px !important;
  border-color: var(--ui-border) !important;
}
html[data-ui-theme="midnight"] .index-wrapper .el-button:not(.el-button--primary) {
  background-color: var(--ui-card) !important;
  color: var(--ui-text) !important;
}
html[data-ui-theme] .el-dialog,
html[data-ui-theme] .el-popover,
html[data-ui-theme] .el-select-dropdown {
  background-color: var(--ui-card) !important;
  color: var(--ui-text) !important;
  border-color: var(--ui-border) !important;
  border-radius: 14px !important;
}
html[data-ui-theme] .el-dialog__title,
html[data-ui-theme] .el-select-dropdown__item {
  color: var(--ui-text) !important;
}
html[data-ui-theme] .el-select-dropdown__item.hover,
html[data-ui-theme] .el-select-dropdown__item:hover {
  background-color: var(--ui-side) !important;
}

.reader-search-btn {
  flex-shrink: 0;
  height: 28px;
  padding: 0 12px;
  border: none;
  border-radius: 14px;
  background: var(--ui-accent, #007AFF);
  color: #fff;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  line-height: 28px;
  white-space: nowrap;
  box-shadow: 0 2px 6px rgba(0, 0, 0, 0.12);
}
.reader-search-btn:active {
  transform: scale(0.96);
}

#reader-mobile-settings-toggle {
  display: none;
  margin-top: 10px;
  width: 100%;
  height: 32px;
  border-radius: 10px;
  border: 1px solid var(--ui-border);
  background: var(--ui-card);
  color: var(--ui-muted);
  font-size: 12px;
  cursor: pointer;
  align-items: center;
  justify-content: center;
  gap: 6px;
}

#reader-fab-bar {
  position: fixed;
  right: 14px;
  bottom: calc(16px + env(safe-area-inset-bottom, 0px));
  z-index: 9999;
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
#reader-theme-fab,
#reader-refresh-fab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 36px;
  padding: 0 13px;
  border-radius: 999px;
  border: 1px solid var(--ui-border);
  background: var(--ui-card);
  color: var(--ui-text);
  font-size: 13px;
  font-weight: 500;
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.16);
  cursor: pointer;
}
#reader-refresh-fab:disabled {
  opacity: 0.7;
  cursor: default;
}
#reader-theme-menu {
  position: fixed;
  right: 14px;
  bottom: calc(60px + env(safe-area-inset-bottom, 0px));
  z-index: 9999;
  display: none;
  flex-direction: column;
  gap: 6px;
  padding: 10px;
  border-radius: 14px;
  border: 1px solid var(--ui-border);
  background: var(--ui-card);
  box-shadow: 0 8px 28px rgba(0, 0, 0, 0.22);
  min-width: 148px;
}
#reader-theme-menu.open {
  display: flex;
}
.reader-theme-opt {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 10px;
  border-radius: 9px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ui-text);
  font-size: 13px;
  cursor: pointer;
  text-align: left;
}
.reader-theme-opt:hover {
  background: var(--ui-side);
}
.reader-theme-opt.active {
  border-color: var(--ui-accent);
  color: var(--ui-accent);
  font-weight: 600;
  background: var(--ui-side);
}

@media (max-width: 768px) {
  html[data-ui-theme] .index-wrapper {
    flex-direction: column !important;
    height: auto !important;
    min-height: 100vh !important;
    overflow-y: auto !important;
    overflow-x: hidden !important;
  }
  html[data-ui-theme] .index-wrapper .navigation-wrapper {
    width: 100% !important;
    min-width: 0 !important;
    height: auto !important;
    margin-left: 0 !important;
    margin-right: 0 !important;
    left: 0 !important;
    transform: none !important;
    position: relative !important;
    border-right: none !important;
    border-bottom: 1px solid var(--ui-border) !important;
  }
  html[data-ui-theme] .index-wrapper .navigation-wrapper .navigation-inner-wrapper {
    padding: 14px 16px 12px 16px !important;
    height: auto !important;
    overflow: visible !important;
  }
  html[data-ui-theme] .index-wrapper .navigation-wrapper .navigation-sub-title {
    margin-top: 6px !important;
    font-size: 13px !important;
  }
  html[data-ui-theme] .index-wrapper .navigation-wrapper .search-wrapper .search-input {
    margin-top: 12px !important;
  }
  #reader-mobile-settings-toggle {
    display: flex !important;
  }
  html[data-ui-theme] .index-wrapper .navigation-wrapper:not(.reader-mobile-expanded) .navigation-inner-wrapper > .search-wrapper ~ *:not(#reader-mobile-settings-toggle) {
    display: none !important;
  }
  html[data-ui-theme] .index-wrapper .navigation-wrapper:not(.reader-mobile-expanded) > :not(.navigation-inner-wrapper) {
    display: none !important;
  }
  html[data-ui-theme] .index-wrapper .navigation-wrapper.reader-mobile-expanded > :not(.navigation-inner-wrapper) {
    position: static !important;
    margin-top: 10px !important;
    padding: 0 16px 12px 16px !important;
  }
  html[data-ui-theme] .index-wrapper .shelf-wrapper {
    width: 100% !important;
    min-width: 0 !important;
    height: auto !important;
    padding: 14px 16px 84px 16px !important;
    box-sizing: border-box !important;
  }
}
</style>"""

js = r"""<script id="reader-pro-ui-js">(function(){
  var UI_VERSION = '20261208-v5';
  var THEMES = [
    { id: 'apple', label: '🍎 苹果极简' },
    { id: 'weread', label: '📖 微信读书' },
    { id: 'parchment', label: '📜 羊皮纸' },
    { id: 'sage', label: '🌿 护眼绿' },
    { id: 'midnight', label: '🌙 午夜黑' }
  ];
  var STORAGE_KEY = 'reader_ui_theme';
  var lastCheckAt = 0;

  function applyTheme(id){
    var valid = THEMES.some(function(t){ return t.id === id; });
    var target = valid ? id : 'apple';
    document.documentElement.setAttribute('data-ui-theme', target);
    try { localStorage.setItem(STORAGE_KEY, target); } catch(e){}
    document.querySelectorAll('.reader-theme-opt').forEach(function(btn){
      var active = btn.getAttribute('data-theme-id') === target;
      btn.classList.toggle('active', active);
      var mark = btn.querySelector('.rt-mark');
      if(mark) mark.textContent = active ? '✓' : '';
    });
  }

  try {
    applyTheme(localStorage.getItem(STORAGE_KEY) || 'apple');
  } catch(e){
    applyTheme('apple');
  }

  function triggerEnter(input){
    ['keydown','keypress','keyup'].forEach(function(type){
      var ev = new KeyboardEvent(type, {key:'Enter', code:'Enter', keyCode:13, which:13, bubbles:true, cancelable:true});
      try { Object.defineProperty(ev, 'keyCode', {get:function(){return 13;}}); } catch(e){}
      try { Object.defineProperty(ev, 'which', {get:function(){return 13;}}); } catch(e){}
      input.dispatchEvent(ev);
    });
    setTimeout(function(){ try { input.blur(); } catch(e){} }, 50);
  }

  function attachSearchButtons(){
    var inputs = document.querySelectorAll('input[placeholder="搜索书籍"],input[placeholder="搜索书籍内容"]');
    inputs.forEach(function(input){
      input.setAttribute('enterkeyhint','search');
      var elInput = input.closest('.el-input') || input.parentElement;
      if(!elInput || elInput.dataset.searchBtnAdded) return;
      elInput.dataset.searchBtnAdded = '1';
      var row = document.createElement('div');
      row.style.cssText = 'display:flex;align-items:center;gap:6px;width:100%;';
      elInput.parentNode.insertBefore(row, elInput);
      elInput.style.flex = '1';
      elInput.style.minWidth = '0';
      row.appendChild(elInput);
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'reader-search-btn';
      btn.textContent = '搜索';
      btn.addEventListener('click', function(e){
        e.preventDefault();
        e.stopPropagation();
        triggerEnter(input);
      });
      row.appendChild(btn);
    });
  }

  function attachMobileCollapse(){
    var nav = document.querySelector('.index-wrapper .navigation-wrapper');
    var inner = nav && nav.querySelector('.navigation-inner-wrapper');
    var searchWrap = inner && inner.querySelector('.search-wrapper');
    if(!nav || !inner || !searchWrap || document.getElementById('reader-mobile-settings-toggle')) return;

    var toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.id = 'reader-mobile-settings-toggle';
    toggleBtn.textContent = nav.classList.contains('reader-mobile-expanded') ? '▲ 收起书源与设置' : '⚙️ 展开书源与设置';
    toggleBtn.addEventListener('click', function(){
      var expanded = nav.classList.toggle('reader-mobile-expanded');
      toggleBtn.textContent = expanded ? '▲ 收起书源与设置' : '⚙️ 展开书源与设置';
    });
    searchWrap.insertAdjacentElement('afterend', toggleBtn);
  }

  function syncServerConfig(force){
    return fetch('/reader3/getUserConfig?_t=' + Date.now(), { cache: 'no-store' })
      .then(function(r){ return r.json(); })
      .then(function(res){
        if(!res || !res.isSuccess || !res.data) return false;
        var data = res.data;
        var serverTs = String(data['@updateTime'] || '');
        var localTs = '';
        try { localTs = localStorage.getItem('reader_synced_cfg_ts') || ''; } catch(e){}
        if(force || (serverTs && serverTs !== localTs)){
          Object.keys(data).forEach(function(k){
            if(!k || k.charAt(0) === '@') return;
            try {
              localStorage.setItem(k, typeof data[k] === 'string' ? data[k] : JSON.stringify(data[k]));
            } catch(e){}
          });
          try { localStorage.setItem('reader_synced_cfg_ts', serverTs); } catch(e){}
          return true;
        }
        return false;
      })
      .catch(function(){ return false; });
  }

  function clearCachesAndReload(verTag){
    try {
      if('serviceWorker' in navigator && navigator.serviceWorker.getRegistrations){
        navigator.serviceWorker.getRegistrations().then(function(regs){
          regs.forEach(function(reg){ try { reg.unregister(); } catch(e){} });
        }).catch(function(){});
      }
    } catch(e){}
    try {
      if(window.caches && window.caches.keys){
        window.caches.keys().then(function(keys){
          keys.forEach(function(k){ try { window.caches.delete(k); } catch(e){} });
        }).catch(function(){});
      }
    } catch(e){}
    var targetUrl = window.location.origin + '/?v=' + encodeURIComponent(verTag || String(Date.now())) + (window.location.hash || '');
    window.location.assign(targetUrl);
    setTimeout(function(){ window.location.href = targetUrl; }, 300);
  }

  function checkForUpdates(){
    if(!document.querySelector('.index-wrapper')) return;
    var now = Date.now();
    if(now - lastCheckAt < 30000) return;
    lastCheckAt = now;
    fetch('/?_ui_chk=' + now, { cache: 'no-store' })
      .then(function(r){ return r.text(); })
      .then(function(html){
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var meta = doc.querySelector('meta[name="reader-ui-ver"]');
        var serverVer = meta ? meta.getAttribute('content') : '';
        if(serverVer && serverVer !== UI_VERSION){
          var prevVer = '';
          try { prevVer = sessionStorage.getItem('reader_reloaded_ver') || ''; } catch(e){}
          if(prevVer !== serverVer){
            try { sessionStorage.setItem('reader_reloaded_ver', serverVer); } catch(e){}
            clearCachesAndReload(serverVer);
            return;
          }
        }
        return syncServerConfig(false).then(function(updated){
          if(!updated) return;
          var syncedTs = '';
          var prevCfg = '';
          try {
            syncedTs = localStorage.getItem('reader_synced_cfg_ts') || '';
            prevCfg = sessionStorage.getItem('reader_reloaded_cfg') || '';
          } catch(e){}
          if(syncedTs && prevCfg !== syncedTs){
            try { sessionStorage.setItem('reader_reloaded_cfg', syncedTs); } catch(e){}
            clearCachesAndReload('cfg-' + Date.now());
          }
        });
      })
      .catch(function(){});
  }

  function mountThemeSwitcher(){
    if(document.getElementById('reader-fab-bar')) return;
    var menu = document.createElement('div');
    menu.id = 'reader-theme-menu';
    THEMES.forEach(function(t){
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'reader-theme-opt';
      b.setAttribute('data-theme-id', t.id);
      b.innerHTML = '<span>' + t.label + '</span><span class="rt-mark"></span>';
      b.addEventListener('click', function(){
        applyTheme(t.id);
        menu.classList.remove('open');
      });
      menu.appendChild(b);
    });

    var bar = document.createElement('div');
    bar.id = 'reader-fab-bar';

    var refreshFab = document.createElement('button');
    refreshFab.type = 'button';
    refreshFab.id = 'reader-refresh-fab';
    refreshFab.textContent = '🔄 刷新';
    refreshFab.addEventListener('click', function(e){
      e.stopPropagation();
      if(refreshFab.disabled) return;
      refreshFab.disabled = true;
      refreshFab.textContent = '刷新中...';
      refreshFab.setAttribute('data-stage', 'clicked');
      setTimeout(function(){
        refreshFab.disabled = false;
        refreshFab.textContent = '🔄 刷新';
      }, 3000);
      var hardTimer = setTimeout(function(){
        refreshFab.setAttribute('data-stage', 'timeout');
        clearCachesAndReload(String(Date.now()));
      }, 1500);
      syncServerConfig(true)
        .catch(function(){})
        .then(function(){
          clearTimeout(hardTimer);
          refreshFab.setAttribute('data-stage', 'reloading');
          clearCachesAndReload(String(Date.now()));
        });
    });

    var fab = document.createElement('button');
    fab.type = 'button';
    fab.id = 'reader-theme-fab';
    fab.textContent = '🎨 换肤';
    fab.addEventListener('click', function(e){
      e.stopPropagation();
      menu.classList.toggle('open');
    });

    document.addEventListener('click', function(e){
      if(!menu.contains(e.target) && e.target !== fab){
        menu.classList.remove('open');
      }
    });

    bar.appendChild(refreshFab);
    bar.appendChild(fab);
    document.body.appendChild(menu);
    document.body.appendChild(bar);
    applyTheme(document.documentElement.getAttribute('data-ui-theme') || 'apple');
  }

  function updateFabVisibility(){
    var bar = document.getElementById('reader-fab-bar');
    var menu = document.getElementById('reader-theme-menu');
    if(!bar) return;
    var onHome = !!document.querySelector('.index-wrapper');
    bar.style.display = onHome ? 'inline-flex' : 'none';
    if(!onHome && menu) menu.classList.remove('open');
  }

  function initAll(){
    mountThemeSwitcher();
    attachSearchButtons();
    attachMobileCollapse();
    updateFabVisibility();
    setTimeout(checkForUpdates, 1500);
  }

  if(document.readyState === 'loading'){
    document.addEventListener('DOMContentLoaded', initAll);
  } else {
    initAll();
  }
  document.addEventListener('visibilitychange', function(){
    if(document.visibilityState === 'visible') checkForUpdates();
  });
  window.addEventListener('hashchange', updateFabVisibility);
  new MutationObserver(function(){
    attachSearchButtons();
    attachMobileCollapse();
    updateFabVisibility();
  }).observe(document.documentElement, {childList:true, subtree:true});
})();</script>"""


def patch_html(raw: str, ui_version: str = DEFAULT_UI_VERSION) -> str:
    if "</head>" not in raw:
        raise ValueError("</head> not found in input HTML")
    if "</body>" not in raw:
        raise ValueError("</body> not found in input HTML")
    safe_meta_ver = html.escape(ui_version, quote=True)
    js_with_ver = js.replace(
        "var UI_VERSION = '20261208-v5';",
        f"var UI_VERSION = {json.dumps(ui_version)};",
        1,
    )
    patched = raw.replace("</head>", f'<meta name="reader-ui-ver" content="{safe_meta_ver}"></head>', 1)
    return patched.replace("</body>", css + js_with_ver + "</body>", 1)


def extract_index_from_jar(jar_path: str) -> str:
    with zipfile.ZipFile(jar_path, "r") as zf:
        return zf.read("BOOT-INF/classes/web/index.html").decode("utf-8")


def extract_index_html(docker_image: str, ssh_target: str = "") -> str:
    if not _SAFE_IMAGE_RE.fullmatch(docker_image):
        raise ValueError(f"Unsafe docker image reference: {docker_image!r}")
    docker_cmd = [
        "docker", "run", "--rm", "--entrypoint", "sh", docker_image,
        "-c", "unzip -p /app/bin/reader.jar BOOT-INF/classes/web/index.html",
    ]
    if ssh_target:
        if not _SAFE_SSH_RE.fullmatch(ssh_target):
            raise ValueError(f"Unsafe ssh target: {ssh_target!r}")
        remote_cmd = " ".join(shlex.quote(arg) for arg in docker_cmd)
        cmd = ["ssh", "-o", "BatchMode=yes", ssh_target, remote_cmd]
    else:
        cmd = docker_cmd
    return subprocess.check_output(cmd).decode("utf-8")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Inject mobile-friendly & iOS PWA auto-update UI patch into Legado Web index.html."
    )
    parser.add_argument("--input-html", default="", help="Patch an existing local index.html")
    parser.add_argument("--input-jar", default="", help="Extract & patch index.html directly from a local reader.jar")
    parser.add_argument("--docker-image", default="ddsderek/reader:latest", help="Docker image to extract index.html from")
    parser.add_argument("--ssh-target", default=os.environ.get("READER_SSH_TARGET", ""), help="Optional user@host to run Docker extraction via SSH")
    parser.add_argument("--ui-version", default=DEFAULT_UI_VERSION, help="UI version meta tag (bump on every change)")
    parser.add_argument("--output", default="./out/index.html", help="Output path for patched index.html")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.input_html:
        raw = pathlib.Path(args.input_html).read_text(encoding="utf-8")
    elif args.input_jar:
        raw = extract_index_from_jar(args.input_jar)
    else:
        raw = extract_index_html(args.docker_image, ssh_target=args.ssh_target)

    patched = patch_html(raw, ui_version=args.ui_version)
    out = pathlib.Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(patched, encoding="utf-8")
    print(f"PATCHED_OK version={args.ui_version} bytes={len(patched)} out={out}")


if __name__ == "__main__":
    main()

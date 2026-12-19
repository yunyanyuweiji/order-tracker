/*
 * Haloo POD 订单查询助手 —— 页面面板 + 自动查询
 * 运行在 hailaopod.com 的订单页，或由扩展图标按需注入。
 */
(function () {
  'use strict';

  if (window.__hallaHelperLoaded) return;
  window.__hallaHelperLoaded = true;

  var VERSION = '1.8.0';
  var TARGET_URL = 'https://hailaopod.com/merchant/order-manage/list';
  var PENDING_KEY = 'halla_pending_query';
  var POS_KEY = 'halla_panel_pos';
  var HOST_ID = '__halla_helper_host';

  var ui = null;
  var busy = false;
  var lastRaw = '';
  // 当前自动化操作所在的文档：通常是顶层页面，也可能是站内同源 iframe
  var DOC = document;
  // 后台静默查询：由 background 触发，在订单标签页里跑，不碰面板 UI
  var SILENT = false;
  // 本页正在等待的后台查询 id（点击「查询」后由 background 回传结果）
  var pendingRequestId = null;
  var queryStartAt = 0;

  // 一次最多查多少个单号；站点默认每页 20 条，所以按 20 个一批查，避免翻页丢数据
  var MAX_QUERIES = 100;
  var CHUNK_SIZE = 20;
  // 最近一次查询的全部结果（「批量导出 Excel」用）
  var lastResults = [];

  /* ============================ 工具 ============================ */

  function sleep(ms) {
    return new Promise(function (r) {
      setTimeout(r, ms);
    });
  }

  function norm(s) {
    return String(s == null ? '' : s)
      .replace(/\u00a0/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
  }

  /**
   * 从输入框内容里拆出单号：逗号 / 空格 / 分号 / 顿号 / 换行 都算分隔符。
   * 顺便去掉粘贴时常见的外层括号，去重（忽略大小写），最多保留 MAX_QUERIES 个。
   */
  function parseQueries(text) {
    var parts = String(text == null ? '' : text).split(/[\s,，、;；|]+/);
    var out = [];
    var seen = {};
    for (var i = 0; i < parts.length; i++) {
      var v = parts[i]
        .replace(/^[\[\]【】()（）<>《》"'“”]+/, '')
        .replace(/[\[\]【】()（）<>《》"'“”]+$/, '')
        .trim();
      if (!v) continue;
      var key = v.toUpperCase();
      if (seen[key]) continue;
      seen[key] = 1;
      out.push(v);
      if (out.length >= MAX_QUERIES) break;
    }
    return out;
  }

  function chunkQueries(list, size) {
    var step = size || CHUNK_SIZE;
    var chunks = [];
    for (var i = 0; i < list.length; i += step) chunks.push(list.slice(i, i + step));
    return chunks;
  }

  var PAGE_SIZE_RE = /(\d{1,3})\s*条\s*\/\s*页/;
  var PAGE_SIZE_OPTIONS = [20, 50, 100, 200];

  // 真实站点的分页挡位（用户提供的 DOM）：.ant-select.ant-pagination-options-size-changer
  //   > .ant-select-selector > .ant-select-selection-item「20 条/页」
  //   下拉就嵌在同一个 .ant-select 里，选项是 .ant-select-item-option
  var PAGE_TRIGGER_SEL = [
    '.ant-pagination-options-size-changer .ant-select-selector',
    '.ant-pagination-options-size-changer',
    '.ant-pagination .ant-select-selector',
    '.el-pagination__sizes .el-input__inner',
    '.ant-select-selector',
    '.ant-select-selection-item'
  ].join(',');

  /** 找到底部分页的「N 条/页」控件（返回可点的节点） */
  function findPageSizeTrigger(root) {
    var docs = root ? [root] : allDocs();
    for (var d = 0; d < docs.length; d++) {
      var doc = docs[d];
      var els = [];
      try {
        els = doc.querySelectorAll(PAGE_TRIGGER_SEL);
      } catch (e) {
        els = [];
      }
      var best = null;
      var bestScore = 9;
      for (var i = 0; i < els.length; i++) {
        var el = els[i];
        var t = norm(el.textContent);
        if (!PAGE_SIZE_RE.test(t)) continue;
        if (t.length > 24) continue;
        if (!isVisible(el)) continue;
        // 越贴近分页栏越可信；可点的 selector 优先
        var score = el.closest && el.closest('.ant-pagination, .el-pagination') ? 0 : 2;
        if (el.classList && el.classList.contains('ant-select-selector')) score -= 1;
        if (score < bestScore) {
          bestScore = score;
          best = el;
        }
      }
      if (best) return best;
    }
    // 兜底：按文本节点找，并把点击目标修正到 .ant-select-selector（点外层容器不一定能展开）
    for (var d2 = 0; d2 < docs.length; d2++) {
      var anchors;
      try {
        anchors = textAnchors(
          docs[d2],
          function (v) {
            var t = norm(v);
            return t.length <= 20 && PAGE_SIZE_RE.test(t);
          },
          40
        );
      } catch (e) {
        anchors = [];
      }
      for (var j = 0; j < anchors.length; j++) {
        var a = anchors[j];
        if (!isVisible(a) || !isShownDeep(a)) continue;
        var sel = a.closest && a.closest('.ant-select-selector');
        return sel || a;
      }
    }
    return null;
  }

  var PAGE_OPTION_RE = /^\d{1,3}\s*条\s*\/\s*页$/;

  /** 收集「N 条/页」的下拉选项（下拉就嵌在 .ant-pagination-options-size-changer 里） */
  function pageSizeOptionEls(docs) {
    var out = [];
    function take(el) {
      if (!el || el.nodeType !== 1 || out.indexOf(el) >= 0) return;
      var t = norm(el.textContent);
      if (t.length > 16 || !PAGE_OPTION_RE.test(t)) return;
      if (PAGE_SIZE_OPTIONS.indexOf(parseInt(t, 10)) < 0) return;
      if (!isVisible(el) || !isShownDeep(el)) return;
      out.push(el);
    }
    for (var d = 0; d < docs.length; d++) {
      var doc = docs[d];
      var opts = [];
      try {
        opts = doc.querySelectorAll(
          '.ant-pagination-options-size-changer .ant-select-item-option,' +
            '.ant-select-item-option,.el-select-dropdown__item'
        );
      } catch (e) {
        opts = [];
      }
      for (var i = 0; i < opts.length; i++) take(opts[i]);
      if (out.length) continue;
      // 兜底：按文本节点找，取最近的选项型祖先
      var anchors;
      try {
        anchors = textAnchors(
          doc,
          function (v) {
            var t = norm(v);
            return t.length <= 14 && PAGE_OPTION_RE.test(t);
          },
          40
        );
      } catch (e2) {
        anchors = [];
      }
      for (var k = 0; k < anchors.length; k++) {
        var a = anchors[k];
        take((a.closest && a.closest('.ant-select-item-option,[role="option"],.el-select-dropdown__item')) || a);
      }
    }
    return out;
  }

  function pageSizeOf(el) {
    var m = norm(el && el.textContent).match(/(\d{1,3})\s*条\s*\/\s*页/);
    return m ? parseInt(m[1], 10) : 0;
  }

  /** 连祖先一起看是否真的显示（下拉收起时选项也在 DOM 里） */
  function isShownDeep(el) {
    var n = el;
    var w = winOf(el);
    while (n && n.nodeType === 1) {
      var cs = w.getComputedStyle(n);
      if (cs.display === 'none' || cs.visibility === 'hidden') return false;
      n = n.parentNode;
    }
    return true;
  }

  /** 读当前每页条数；读不到就返回 0 */
  function detectPageSize() {
    var el = findPageSizeTrigger();
    return el ? pageSizeOf(el) : 0;
  }

  /** 尽量把每页条数调到 size（100 / 200）：点了没生效也不算错 */
  async function ensurePageSize(size) {
    var cur = detectPageSize();
    if (cur >= size) return cur;

    var trig = findPageSizeTrigger();
    if (!trig) return cur || 0;

    var before = rowSignature();
    setStatus('把每页条数调到 ' + size + ' …', 'run');

    function pick(minSize) {
      return pageSizeOptionEls(allDocs()).filter(function (el) {
        return pageSizeOf(el) >= minSize;
      });
    }

    clickEl(trig);
    await waitMutation(500);
    var cands = pick(size);
    if (!cands.length) {
      // 有些实现要抬手点「20 条/页」这几个字才展开
      var itemEl = trig.querySelector && trig.querySelector('.ant-select-selection-item');
      if (itemEl && itemEl !== trig) {
        clickEl(itemEl);
        await waitMutation(500);
        cands = pick(size);
      }
    }
    if (!cands.length) {
      // 没找到 100/200 挡位：关掉下拉，按现在的条数分批
      try {
        clickEl(trig);
      } catch (e) {}
      return cur || 0;
    }

    var want = cands[0];
    for (var i = 1; i < cands.length; i++) {
      if (pageSizeOf(cands[i]) < pageSizeOf(want)) want = cands[i];
    }
    var wantN = pageSizeOf(want);

    clickEl(want);
    await waitMutation(900);
    // 换页大小会重新拉一次列表：等选中值变了或表格变了
    await waitFor(
      function () {
        return detectPageSize() >= wantN || rowSignature() !== before;
      },
      1500,
      100
    );
    return detectPageSize() || wantN;
  }


  function winOf(el) {
    return (el && el.ownerDocument && el.ownerDocument.defaultView) || window;
  }

  function isVisible(el) {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    var r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    var w = winOf(el);
    var cs = w.getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0';
  }

  function depthOf(el) {
    var d = 0;
    var n = el;
    while (n && n.parentElement) {
      d++;
      n = n.parentElement;
    }
    return d;
  }

  function insidePanel(el) {
    return !!(el && el.closest && el.closest('#' + HOST_ID));
  }

  /**
   * 顶层文档 + 同源 iframe（含嵌套）里的文档。
   * 有些 ERP 把工作区放在 iframe 里，只在顶层找元素是找不到筛选区的。
   */
  function allDocs() {
    var out = [document];
    var seen = [document];
    function walk(root, depth) {
      if (!root || depth > 4 || !root.querySelectorAll) return;
      // 有的组件库（含自定义元素）把界面塞进 shadow root 里
      try {
        var all = root.querySelectorAll('*');
        for (var s = 0; s < all.length; s++) {
          var sr = all[s].shadowRoot;
          if (sr && seen.indexOf(sr) < 0) {
            seen.push(sr);
            out.push(sr);
            walk(sr, depth + 1);
          }
        }
      } catch (e) {}
      var frames = root.querySelectorAll('iframe,frame');
      for (var i = 0; i < frames.length; i++) {
        var fd = null;
        try {
          fd = frames[i].contentDocument;
        } catch (e) {
          fd = null;
        }
        if (!fd || seen.indexOf(fd) >= 0) continue;
        seen.push(fd);
        out.push(fd);
        walk(fd, depth + 1);
      }
    }
    walk(document, 0);
    return out;
  }

  function climbTo(el, pred, maxUp) {
    var n = el;
    var i = 0;
    var lim = maxUp || 8;
    while (n && i <= lim) {
      if (pred(n)) return n;
      n = n.parentElement;
      i++;
    }
    return null;
  }

  function isTargetPage() {
    return (
      /(^|\.)hailaopod\.com$/i.test(location.hostname) &&
      location.pathname.indexOf('/merchant/order-manage/list') === 0
    );
  }

  /* ============================ 找元素 ============================ */

  var TEXT_SEL = 'span,a,button,label,li,div,p,i,em,strong,b,td,th,h1,h2,h3,h4,h5';

  /* ------------------------------------------------------------------
   * 提速关键：同一个页面里第二次查询不再整页扫描
   *   1) EL_CACHE 缓存「全部订单 / 搜索框 / 类型按钮」这些不变的元素
   *   2) 找文字改用 TreeWalker 只看文本节点的 nodeValue，
   *      不再对每个元素调 textContent（那是 O(子树)，整页扫一遍要几百毫秒）
   * ------------------------------------------------------------------ */

  var EL_CACHE = { sidebar: null, chip: null, input: null };

  function cachedOk(key, test) {
    var el = EL_CACHE[key];
    if (!el || !el.isConnected) {
      EL_CACHE[key] = null;
      return null;
    }
    try {
      if (test && !test(el)) {
        EL_CACHE[key] = null;
        return null;
      }
    } catch (e) {
      EL_CACHE[key] = null;
      return null;
    }
    return el;
  }

  /** 遍历文本节点，返回「文字命中」的直接父元素（限流上限 limit 个） */
  function textAnchors(root, test, limit) {
    var out = [];
    try {
      if (!root) return out;
      var doc = root.nodeType === 9 ? root : root.ownerDocument;
      if (!doc || !doc.createTreeWalker) return out;
      var rootEl = root.nodeType === 9 ? root.body || root.documentElement : root;
      if (!rootEl) return out;
      var walker = doc.createTreeWalker(rootEl, 4 /* NodeFilter.SHOW_TEXT */, null);
      var max = limit || 80;
      var guard = 0;
      var n;
      while ((n = walker.nextNode())) {
        if (++guard > 60000) break;
        var v = n.nodeValue;
        if (!v || !test(v)) continue;
        var p = n.parentNode;
        if (!p || p.nodeType !== 1) continue;
        if (insidePanel(p)) continue;
        out.push(p);
        if (out.length >= max) break;
      }
    } catch (e) {}
    return out;
  }

  function findTextEl(text, root) {
    var doc = root || DOC;
    if (!doc || !doc.querySelectorAll) return null;

    // 快路径：文本节点直接命中，再往上找「整段文字就是它」的元素
    var anchors = textAnchors(
      doc,
      function (v) {
        return norm(v).replace(/[\s:：]+$/, '') === text;
      },
      40
    );
    var fast = null;
    var fastDepth = -1;
    for (var a = 0; a < anchors.length; a++) {
      var hit = climbTo(
        anchors[a],
        function (n) {
          if (insidePanel(n)) return false;
          var raw = n.textContent;
          if (!raw || raw.length > text.length + 40) return false;
          return norm(raw).replace(/[\s:：]+$/, '') === text;
        },
        3
      );
      if (hit && isVisible(hit)) {
        var dd = depthOf(hit);
        if (dd > fastDepth) {
          fastDepth = dd;
          fast = hit;
        }
      }
    }
    if (fast) return fast;

    // 兜底：文字被拆成多个节点时，退回整页扫一遍
    var els = doc.querySelectorAll(TEXT_SEL);
    var best = null;
    var bestDepth = -1;
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (insidePanel(el)) continue;
      var raw = el.textContent;
      if (!raw || raw.length > text.length + 40) continue;
      var t = norm(raw).replace(/[\s:：]+$/, '');
      if (t !== text) continue;
      if (!isVisible(el)) continue;
      var d = depthOf(el);
      if (d > bestDepth) {
        bestDepth = d;
        best = el;
      }
    }
    return best;
  }

  function clickEl(el) {
    if (!el) return false;
    var target =
      el.closest('button,a,label,li,[role="button"],[role="menuitem"],[role="tab"]') || el;
    var w = winOf(el);
    var rect = target.getBoundingClientRect();
    var opts = {
      bubbles: true,
      cancelable: true,
      view: w,
      button: 0,
      clientX: rect.left + rect.width / 2,
      clientY: rect.top + rect.height / 2
    };
    var P = w.PointerEvent || w.MouseEvent || MouseEvent;
    try {
      target.dispatchEvent(new P('pointerdown', opts));
      target.dispatchEvent(new w.MouseEvent('mousedown', opts));
      target.dispatchEvent(new P('pointerup', opts));
      target.dispatchEvent(new w.MouseEvent('mouseup', opts));
      target.dispatchEvent(new w.MouseEvent('click', opts));
    } catch (e) {
      try {
        target.click();
      } catch (e2) {
        return false;
      }
    }
    return true;
  }

  function rgbOf(str) {
    var m = /rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/.exec(str || '');
    if (!m) return null;
    return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
  }

  function isActiveColor(str) {
    var c = rgbOf(str);
    if (!c || c.a < 0.15) return false;
    if (c.b - c.r >= 120 && c.b >= 180) return true; // 主蓝 #1677ff / #2b7cff
    if (c.b >= 235 && c.b - c.r >= 12 && c.b - c.g >= 6) return true; // 选中浅蓝底 #e8f0ff
    return false;
  }

  function looksActive(el) {
    var n = el;
    var i = 0;
    while (n && i < 6) {
      if (n.nodeType === 1) {
        var cls = '';
        try {
          cls =
            typeof n.className === 'string'
              ? n.className
              : (n.getAttribute && n.getAttribute('class')) || '';
        } catch (e) {}
        if (/(^|[\s_-])(active|selected|current|checked|is-active)([\s_-]|$)/i.test(cls)) return true;
        if (
          n.getAttribute &&
          (n.getAttribute('aria-selected') === 'true' || n.getAttribute('aria-checked') === 'true')
        )
          return true;
        if (i <= 2) {
          try {
            var cs = winOf(n).getComputedStyle(n);
            if (isActiveColor(cs.backgroundColor) || isActiveColor(cs.borderTopColor)) return true;
          } catch (e) {}
        }
      }
      n = n.parentElement;
      i++;
    }
    return false;
  }

  /* -------------------- 左侧「全部订单」 -------------------- */

  function sidebarText(el) {
    return norm(el.textContent)
      .replace(/\(\s*\d+\s*\)/g, '')
      .trim();
  }

  /** 快路径：从文本节点往上爬，只对很小的子树读 textContent */
  function findSidebarItemIn(doc, text) {
    var w = doc.defaultView || window;
    var limitX = (w.innerWidth || 1920) * 0.45;
    var anchors = textAnchors(
      doc,
      function (v) {
        var t = norm(v);
        return t === text || t.indexOf(text) === 0;
      },
      120
    );
    var best = null;
    var bestDepth = -1;
    var loose = null;
    var looseDepth = -1;
    for (var a = 0; a < anchors.length; a++) {
      var n = anchors[a];
      var up = 0;
      while (n && up < 5) {
        if (n.nodeType === 1 && !insidePanel(n)) {
          var t = sidebarText(n);
          if (t === text || t.indexOf(text) === 0) {
            var rect = n.getBoundingClientRect();
            if (rect.left <= limitX) {
              var d = depthOf(n);
              if (isVisible(n)) {
                if (d > bestDepth) {
                  bestDepth = d;
                  best = n;
                }
              } else if (d > looseDepth) {
                looseDepth = d;
                loose = n;
              }
            }
          }
        }
        n = n.parentElement;
        up++;
      }
    }
    if (best || loose) return best || loose;
    return findSidebarItemLoose(doc, text, limitX);
  }

  /** 兜底：整页扫（标签被拆成多个节点时才走这里） */
  function findSidebarItemLoose(doc, text, limitX) {
    var els = doc.querySelectorAll('li,a,div,span');
    var best = null;
    var bestDepth = -1;
    var loose = null;
    var looseDepth = -1;
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (insidePanel(el)) continue;
      var t = sidebarText(el);
      if (t !== text && t.indexOf(text) !== 0) continue;
      var rect = el.getBoundingClientRect();
      if (rect.left > limitX) continue;
      var d = depthOf(el);
      if (isVisible(el)) {
        if (d > bestDepth) {
          bestDepth = d;
          best = el;
        }
      } else if (d > looseDepth) {
        looseDepth = d;
        loose = el;
      }
    }
    return best || loose;
  }

  function findSidebarItem(text) {
    var hit = cachedOk('sidebar', function (el) {
      var t = sidebarText(el);
      return t === text || t.indexOf(text) === 0;
    });
    if (hit) return hit;
    var docs = allDocs();
    for (var i = 0; i < docs.length; i++) {
      var el = findSidebarItemIn(docs[i], text);
      if (el) {
        EL_CACHE.sidebar = el;
        return el;
      }
    }
    return null;
  }

  /* -------------------- 搜索类型「物流单号」 -------------------- */

  function chipIn(scope, name) {
    // 快路径：文本节点命中后往上爬（子树都很小，textContent 很便宜）
    var anchors = textAnchors(
      scope || DOC,
      function (v) {
        return norm(v).replace(/[\s:：]+$/, '') === name;
      },
      40
    );
    var best = null;
    var bestDepth = -1;
    var loose = null;
    var looseDepth = -1;
    for (var a = 0; a < anchors.length; a++) {
      var n = anchors[a];
      var up = 0;
      while (n && up < 4) {
        if (n.nodeType === 1 && !insidePanel(n) && !(n.closest && n.closest('table'))) {
          if (norm(n.textContent).replace(/[\s:：]+$/, '') === name) {
            var d = depthOf(n);
            if (isVisible(n)) {
              if (d > bestDepth) {
                bestDepth = d;
                best = n;
              }
            } else if (d > looseDepth) {
              looseDepth = d;
              loose = n;
            }
          }
        }
        n = n.parentElement;
        up++;
      }
    }
    if (best || loose) return best || loose;

    var els = (scope || DOC).querySelectorAll('span,a,button,label,li,div,i,em,b');
    best = null;
    bestDepth = -1;
    loose = null;
    looseDepth = -1;
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (insidePanel(el)) continue;
      if (el.closest('table')) continue;
      var t = norm(el.textContent).replace(/[\s:：]+$/, '');
      if (t !== name) continue;
      var d2 = depthOf(el);
      if (isVisible(el)) {
        if (d2 > bestDepth) {
          bestDepth = d2;
          best = el;
        }
      } else if (d2 > looseDepth) {
        looseDepth = d2;
        loose = el;
      }
    }
    return best || loose;
  }

  function findTypeChip(name) {
    var hit = cachedOk('chip', function (el) {
      return norm(el.textContent).replace(/[\s:：]+$/, '') === name && isVisible(el);
    });
    if (hit) return hit;
    var found = findTypeChipScan(name);
    if (found) EL_CACHE.chip = found;
    return found;
  }

  function findTypeChipScan(name) {
    // 1) 从「搜索类型」标签往下找那一行
    var label = findTextEl('搜索类型');
    if (label) {
      var row = climbTo(
        label,
        function (n) {
          return (
            !!n.textContent &&
            n.textContent.indexOf(name) >= 0 &&
            n.textContent.length < 1500 &&
            !(n.closest && n.closest('table'))
          );
        },
        8
      );
      var chip = chipIn(row || DOC, name);
      if (chip) return chip;
    }
    // 2) 没有标签：在搜索输入框上方那一带找
    var input = findSearchInput();
    if (input) {
      var area = climbTo(
        input,
        function (n) {
          var t = norm(n.textContent);
          return t.indexOf('搜索') >= 0 && t.length < 3000 && !(n.closest && n.closest('table'));
        },
        12
      );
      var chip2 = chipIn(area || DOC, name);
      if (chip2) return chip2;
    }
    // 3) 全文档兜底
    return chipIn(DOC, name);
  }

  async function ensureSearchType(name) {
    var chip = findTypeChip(name);
    if (!chip) {
      // 找不到类型按钮：只要输入框提示词已经是「物流单号」就认为类型正确
      var cur = findSearchInput();
      return !!(cur && (cur.getAttribute('placeholder') || '').indexOf(name) >= 0);
    }
    if (looksActive(chip)) return true;
    clickEl(chip);
    await sleep(180);
    return true;
  }

  /* -------------------- 搜索输入框 / 搜索按钮 -------------------- */

  function visibleInputs(scope, sel) {
    return Array.prototype.slice.call((scope || DOC).querySelectorAll(sel)).filter(function (el) {
      if (insidePanel(el)) return false;
      if (el.readOnly || el.disabled) return false;
      return isVisible(el);
    });
  }

  /**
   * 搜索内容输入框：先用 placeholder（真实页面是「多个物流单号用逗号或空格隔开」），
   * 再退回「搜索内容」标签，最后才用“顶部最宽的文本框”。
   */
  function findSearchInputIn(doc) {
    if (!doc || !doc.querySelectorAll) return null;
    // 1) 站点真实结构：Ant Design 输入框（placeholder 会随搜索类型变化）
    var site = visibleInputs(
      doc,
      'input.ant-input[placeholder*="单号"],input.ant-input[placeholder*="订单号"],input.ant-input[placeholder*="物流"]'
    );
    if (site.length) return site[0];

    var ins = visibleInputs(
      doc,
      'input[placeholder*="物流"],input[placeholder*="单号"],input[placeholder*="订单号"]'
    );
    if (ins.length) return ins[0];

    var label = findTextEl('搜索内容', doc);
    if (label) {
      var row = climbTo(
        label,
        function (n) {
          return !!n.querySelector('input') && norm(n.textContent).length < 800;
        },
        8
      );
      if (row) {
        var cands = visibleInputs(row, 'input');
        if (cands.length) return cands[0];
      }
    }

    // 3) 忽略可见性再找一次（有些容器用 transform/scale 过渡，rect 可能为 0）
    var loose = [];
    try {
      var c0 = doc.querySelectorAll(
        'input.ant-input,input[placeholder*="物流"],input[placeholder*="单号"],input[placeholder*="订单号"]'
      );
      for (var i0 = 0; i0 < c0.length; i0++) {
        if (!insidePanel(c0[i0]) && !c0[i0].disabled && !c0[i0].readOnly) loose.push(c0[i0]);
      }
    } catch (e) {}
    if (loose.length) return loose[0];

    var any = visibleInputs(doc, 'input[type="text"], input:not([type])');
    any = any.filter(function (el) {
      var r = el.getBoundingClientRect();
      return r.top < 900 && r.width >= 120;
    });
    any.sort(function (a, b) {
      return b.getBoundingClientRect().width - a.getBoundingClientRect().width;
    });
    return any[0] || null;
  }

  function findSearchInput() {
    var hit = cachedOk('input', function (el) {
      return el.ownerDocument === DOC && !el.disabled && isVisible(el);
    });
    if (hit) return hit;
    var el = findSearchInputIn(DOC);
    if (el) EL_CACHE.input = el;
    return el;
  }

  /** 找到真正放着筛选区的文档（顶层或站内同源 iframe） */
  function resolveDoc() {
    var docs = allDocs();
    for (var i = 0; i < docs.length; i++) {
      if (findSearchInputIn(docs[i])) return docs[i];
    }
    return null;
  }

  function findSearchButton(input) {
    var doc = (input && input.ownerDocument) || DOC;
    // Ant Design 会把两字按钮渲染成「搜 索」，所以比较时先去掉所有空白
    var flat = function (s) {
      return norm(s).replace(/\s/g, '');
    };
    var scope = null;
    if (input) {
      scope = climbTo(
        input,
        function (n) {
          var t = norm(n.textContent);
          return t.indexOf('高级搜索') >= 0 || t.indexOf('重置') >= 0;
        },
        10
      );
    }
    var roots = scope ? [scope, doc] : [doc];
    for (var ri = 0; ri < roots.length; ri++) {
      var prim = roots[ri].querySelectorAll('button.ant-btn-primary,button');
      for (var pi = 0; pi < prim.length; pi++) {
        if (insidePanel(prim[pi])) continue;
        if (flat(prim[pi].textContent) !== '搜索') continue;
        if (isVisible(prim[pi])) return prim[pi];
      }
      var els = roots[ri].querySelectorAll('button,a,span,div,i');
      var best = null;
      var bestDepth = -1;
      for (var i = 0; i < els.length; i++) {
        var el = els[i];
        if (insidePanel(el)) continue;
        if (el.closest('table')) continue;
        if (flat(el.textContent) !== '搜索') continue;
        if (el.textContent.length > 24) continue;
        if (!isVisible(el)) continue;
        var d = depthOf(el);
        if (d > bestDepth) {
          bestDepth = d;
          best = el;
        }
      }
      if (best) return best;
    }
    return null;
  }

  function fireInput(el, value) {
    var w = winOf(el);
    try {
      var proto =
        w.HTMLTextAreaElement && el instanceof w.HTMLTextAreaElement
          ? w.HTMLTextAreaElement.prototype
          : w.HTMLInputElement && el instanceof w.HTMLInputElement
            ? w.HTMLInputElement.prototype
            : null;
      var desc = proto && Object.getOwnPropertyDescriptor(proto, 'value');
      if (desc && desc.set) desc.set.call(el, value);
      else el.value = value;
    } catch (e) {
      el.value = value;
    }
    try {
      el.dispatchEvent(new w.Event('input', { bubbles: true }));
      el.dispatchEvent(new w.Event('change', { bubbles: true }));
    } catch (e) {}
  }

  /** 填值；某些框架只认真实输入，set 没生效时再用 execCommand 试一次 */
  function setInputValue(el, value) {
    fireInput(el, value);
    if (norm(el.value) === norm(value)) return true;
    try {
      var doc = el.ownerDocument;
      el.focus();
      if (el.select) el.select();
      if (doc.execCommand && doc.execCommand('insertText', false, value)) {
        return norm(el.value) === norm(value);
      }
    } catch (e) {}
    return norm(el.value) === norm(value);
  }

  function pressEnter(el) {
    var w = winOf(el);
    try {
      el.focus();
    } catch (e) {}
    ['keydown', 'keypress', 'keyup'].forEach(function (type) {
      try {
        el.dispatchEvent(
          new (w.KeyboardEvent || KeyboardEvent)(type, {
            key: 'Enter',
            code: 'Enter',
            keyCode: 13,
            which: 13,
            bubbles: true,
            cancelable: true
          })
        );
      } catch (e) {}
    });
  }

  /* ============================ 结果解析 ============================ */

  function findCenterBlock(rowEl) {
    var els = rowEl.querySelectorAll('*');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el.children && el.children.length > 4) continue;
      var t = norm(el.textContent);
      if (t.indexOf('发货中心') !== 0) continue;
      return el;
    }
    return null;
  }

  function collectRows(query, tokens) {
    var q = norm(query);
    var qLoose = q.replace(/\s/g, '');
    var list = tokens && tokens.length ? tokens : parseQueries(query);
    var hasQuery = function (t) {
      if (!q) return true;
      if (t.indexOf(q) >= 0 || t.replace(/\s/g, '').indexOf(qLoose) >= 0) return true;
      for (var i = 0; i < list.length; i++) {
        if (list[i] && t.indexOf(list[i]) >= 0) return true;
      }
      return false;
    };
    var structural = function (el) {
      if (el.id === HOST_ID || insidePanel(el)) return false;
      var t = el.textContent || '';
      if (t.length > 8000) return false;
      if (t.indexOf('商户订单号') < 0) return false;
      if (!/创\s*建\s*[:：]/.test(t)) return false;
      if (t.indexOf('发货中心') < 0) return false;
      return true;
    };

    // 1) 站点真实结构：Ant Design 表格行（搜索结果已经由服务端过滤过）
    var siteRows = [];
    try {
      var trs = DOC.querySelectorAll('tr.ant-table-row');
      for (var s = 0; s < trs.length; s++) {
        if (structural(trs[s])) siteRows.push(trs[s]);
      }
    } catch (e) {}
    if (siteRows.length) {
      var hit = siteRows.filter(function (el) {
        return hasQuery(el.textContent || '');
      });
      if (hit.length) return hit.slice(0, MAX_QUERIES);
      // 单个/少量单号时，服务端已经过滤过，即使文字没匹配上也直接采信
      if (list.length <= 5 && siteRows.length <= 20) return siteRows.slice(0, MAX_QUERIES);
    }

    // 2) 兜底：从「商户订单号」这段文字往上找整行（比整页扫所有 div 快一到两个数量级）
    var anchors = textAnchors(
      DOC,
      function (v) {
        return v.indexOf('商户订单号') >= 0;
      },
      60
    );
    var cands = [];
    for (var a = 0; a < anchors.length; a++) {
      var node = anchors[a];
      var lastHit = null;
      var up = 0;
      while (node && up < 8) {
        if (node.nodeType === 1) {
          if (structural(node)) lastHit = node;
          else if (lastHit) break;
        }
        node = node.parentElement;
        up++;
      }
      if (!lastHit) continue;
      if (cands.indexOf(lastHit) >= 0) continue;
      if (!hasQuery(lastHit.textContent || '')) continue;
      cands.push(lastHit);
    }

    if (!cands.length) {
      // 3) 最后兜底：整页扫（文字被拆开时才会走到，慢但保底）
      var all = DOC.querySelectorAll('tr,li,div,section,article');
      for (var i = 0; i < all.length; i++) {
        var el = all[i];
        if (!structural(el)) continue;
        if (!hasQuery(el.textContent || '')) continue;
        cands.push(el);
      }
    }
    cands.sort(function (a, b) {
      return (a.textContent || '').length - (b.textContent || '').length;
    });
    var out = [];
    for (var j = 0; j < cands.length; j++) {
      var c = cands[j];
      var nested = false;
      for (var k = 0; k < out.length; k++) {
        if (c.contains(out[k])) {
          nested = true;
          break;
        }
      }
      if (!nested) out.push(c);
      if (out.length >= MAX_QUERIES) break;
    }
    return out;
  }

  async function waitFor(pred, timeout, interval) {
    var t0 = Date.now();
    while (Date.now() - t0 < (timeout || 15000)) {
      var v = pred();
      if (v) return v;
      await sleep(interval || 400);
    }
    return null;
  }

  /**
   * 等页面发生一次 DOM 变化（或最多等 timeout 毫秒）。
   * 后台标签页里 setTimeout 会被限流，MutationObserver 不会，所以这里两种一起用：
   * 页面一渲染出来就立刻继续，避免静默查询被限流拖死。
   */
  function waitMutation(timeout) {
    return new Promise(function (resolve) {
      var obs = null;
      var t = setTimeout(done, Math.min(timeout || 900, 1200));
      var finished = false;
      function done() {
        if (finished) return;
        finished = true;
        if (obs) {
          try {
            obs.disconnect();
          } catch (e) {}
        }
        clearTimeout(t);
        resolve();
      }
      try {
        var root = (DOC && (DOC.body || DOC.documentElement)) || document.body;
        obs = new MutationObserver(done);
        obs.observe(root, { childList: true, subtree: true, characterData: true });
      } catch (e) {}
    });
  }

  /** 表格的廉价指纹：行数 + 文字总长 + 轻量哈希，用来判断「结果是否真的换了」 */
  function rowSignature() {
    try {
      var trs = DOC.querySelectorAll('tr.ant-table-row');
      if (!trs.length) {
        var body = DOC.body || DOC.documentElement;
        return 'b:' + ((body && body.textContent && body.textContent.length) || 0);
      }
      var len = 0;
      var hash = 0;
      for (var i = 0; i < trs.length; i++) {
        var s = trs[i].textContent || '';
        len += s.length;
        for (var c = 0; c < s.length; c += 5) hash = (hash * 31 + s.charCodeAt(c)) | 0;
      }
      return trs.length + ':' + len + ':' + hash;
    } catch (e) {
      return 'err';
    }
  }

  async function waitRows(query, timeout, tokens) {
    var t0 = Date.now();
    var lastSig = null;
    var hasTable = false;
    try {
      hasTable = !!DOC.querySelector('tr.ant-table-row');
    } catch (e) {}
    while (Date.now() - t0 < (timeout || 15000)) {
      var sig = hasTable ? rowSignature() : 'no-table';
      if (!hasTable || sig !== lastSig) {
        lastSig = sig;
        var rows = collectRows(query, tokens);
        if (rows.length) return rows;
      }
      if (Date.now() - t0 > 1200) {
        var body = (DOC.body && (DOC.body.innerText || DOC.body.textContent)) || '';
        if (/暂无数据|没有找到|无匹配|无结果|没有查询到|未查询到/.test(body)) {
          throw new Error('没有搜索到结果，请确认物流单号是否正确');
        }
      }
      await waitMutation(180);
    }
    throw new Error('等待搜索结果超时，请稍后重试');
  }

  /* ============================ 诊断 ============================ */

  /** 元素定位摘要：位置/尺寸/可见性，用来判断「找到文本但被判为不可见」这类问题 */
  function rectStr(el) {
    if (!el) return 'null';
    var r = el.getBoundingClientRect();
    var cs = winOf(el).getComputedStyle(el);
    return (
      Math.round(r.left) +
      ',' +
      Math.round(r.top) +
      ' ' +
      Math.round(r.width) +
      'x' +
      Math.round(r.height) +
      ' display=' +
      cs.display +
      ' vis=' +
      cs.visibility +
      ' op=' +
      cs.opacity
    );
  }

  /** 某个文本最匹配的元素（不看可见性） */
  function firstTextEl(text, doc) {
    try {
      var all = doc.querySelectorAll('*');
      for (var i = 0; i < all.length; i++) {
        if (norm(all[i].textContent) === text) return all[i];
      }
    } catch (e) {}
    return null;
  }

  /** 单个文档的结构探针 */
  function probeDoc(d, i) {
    var out = ['  #' + i + ' 探针:'];
    try {
      out.push('    readyState=' + (d.readyState || 'shadow') + ' bodyChildren=' + (d.body ? d.body.childElementCount : -1));
    } catch (e) {
      out.push('    readyState=读取失败');
    }
    try {
      var kids = [];
      var body = d.body;
      if (body) {
        for (var c = 0; c < body.children.length && c < 8; c++) {
          var ch = body.children[c];
          kids.push(
            ch.tagName.toLowerCase() +
              '.' +
              String(ch.className || '')
                .split(' ')
                .slice(0, 2)
                .join('.')
          );
        }
      }
      out.push('    body子节点: ' + (kids.join(' | ') || '无'));
    } catch (e) {}
    var sels = ['input', 'textarea', '.ant-input', '.item', '.title', 'li', 'tr', '.ant-table-row', 'button'];
    var parts = [];
    for (var k = 0; k < sels.length; k++) {
      var n = -1;
      try {
        n = d.querySelectorAll(sels[k]).length;
      } catch (e) {}
      parts.push(sels[k] + '=' + n);
    }
    out.push('    ' + parts.join(' '));

    var ins = [];
    try {
      var list = d.querySelectorAll('input,textarea');
      for (var j = 0; j < list.length && j < 8; j++) {
        ins.push('"' + (list[j].getAttribute('placeholder') || '无') + '" ' + rectStr(list[j]));
      }
    } catch (e) {}
    out.push('    输入框: ' + (ins.length ? ins.join(' ; ') : '无'));

    out.push('    全部订单: ' + (function () {
      var el = firstTextEl('全部订单', d);
      return el ? rectStr(el) : '无此文本';
    })());
    out.push('    物流单号: ' + (function () {
      var el = firstTextEl('物流单号', d);
      return el ? rectStr(el) : '无此文本';
    })());
    out.push('    商户订单号: ' + (function () {
      var el = firstTextEl('商户订单号', d);
      return el ? rectStr(el) : '无此文本';
    })());

    var sh = 0;
    try {
      var all = d.querySelectorAll('*');
      for (var m = 0; m < all.length; m++) if (all[m].shadowRoot) sh++;
    } catch (e) {}
    out.push('    shadowRoots=' + sh);

    var bodyText = '';
    try {
      bodyText = norm((d.body && (d.body.innerText || d.body.textContent)) || '').slice(0, 160);
    } catch (e) {}
    out.push('    bodyText=' + bodyText);
    return out.join('\n');
  }

  /** 「调试信息」：复制一份能让开发者定位问题的简报，而不是只有一行原始文本 */
  function buildDiagnostics() {
    var lines = [];
    lines.push('[Haloo POD] v' + VERSION);
    lines.push('URL: ' + location.href);
    lines.push('DOC: ' + (DOC === document ? 'top' : 'iframe') + ' readyState=' + DOC.readyState);
    var docs = allDocs();
    lines.push('可见文档数: ' + docs.length);
    for (var i = 0; i < docs.length; i++) {
      var d = docs[i];
      var inp = findSearchInputIn(d);
      var href = '';
      try {
        href = d.location ? String(d.location.href).slice(0, 160) : '';
      } catch (e) {
        href = '(跨域)';
      }
      lines.push(
        '  #' +
          i +
          ' ' +
          href +
          ' input=' +
          (inp ? JSON.stringify(inp.getAttribute('placeholder') || '') : 'null')
      );
      if (i < 4) lines.push(probeDoc(d, i));
    }
    var side = findSidebarItem('全部订单');
    lines.push('全部订单: ' + (side ? (looksActive(side) ? '已选中' : '未选中') : '未找到'));
    var chip = findTypeChip('物流单号');
    lines.push('物流单号类型: ' + (chip ? (looksActive(chip) ? '已选中' : '未选中') : '未找到'));
    var btn = findSearchButton(findSearchInput());
    lines.push('搜索按钮: ' + (btn ? norm(btn.textContent) : '未找到'));
    // 分页挡位：以后站点改版，这段 HTML 直接复制给开发者就能定位
    var pagerTrig = findPageSizeTrigger();
    var pagerOpts = pageSizeOptionEls(allDocs());
    lines.push(
      '每页条数: ' +
        (pagerTrig ? pageSizeOf(pagerTrig) : '未找到') +
        ' / 可见挡位: ' +
        (pagerOpts.length
          ? pagerOpts
              .map(function (o) {
                return pageSizeOf(o);
              })
              .join(',')
          : '无')
    );
    if (pagerTrig && pagerTrig.outerHTML) {
      lines.push('分页 HTML: ' + pagerTrig.outerHTML.replace(/\s+/g, ' ').slice(0, 700));
    }
    if (lastRaw) {
      lines.push('---- 上次抓到的行文本 ----');
      lines.push(lastRaw);
    }
    return lines.join('\n');
  }

  /* ============================ 存储 ============================ */

  function putPending(obj) {
    return new Promise(function (resolve) {
      try {
        chrome.storage.local.set({ [PENDING_KEY]: obj }, function () {
          resolve();
        });
      } catch (e) {
        resolve();
      }
    });
  }

  function getPending() {
    return new Promise(function (resolve) {
      try {
        chrome.storage.local.get(PENDING_KEY, function (r) {
          resolve((r && r[PENDING_KEY]) || null);
        });
      } catch (e) {
        resolve(null);
      }
    });
  }

  function clearPending() {
    return new Promise(function (resolve) {
      try {
        chrome.storage.local.remove(PENDING_KEY, function () {
          resolve();
        });
      } catch (e) {
        resolve();
      }
    });
  }

  /* ============================ 自动化主流程 ============================ */

  /** 把结果回传给 background（由它转给真正显示面板的那个标签页） */
  function reportRun(requestId, ok, rows, error, ms, missing) {
    if (!requestId) return;
    try {
      chrome.runtime.sendMessage(
        {
          type: 'HALLA_RUN_RESULT',
          requestId: requestId,
          ok: !!ok,
          rows: rows || null,
          error: error || '',
          ms: ms || 0,
          missing: missing || []
        },
        function () {
          void chrome.runtime.lastError;
        }
      );
    } catch (e) {}
  }

  function secs(ms) {
    return (Math.max(0, ms || 0) / 1000).toFixed(1);
  }

  /** 把一批单号填进搜索框并触发搜索，返回命中的结果行 */
  async function searchChunk(input, chunk, batch) {
    var qtext = chunk.join(' ');
    setInputValue(input, qtext);
    var btn = findSearchButton(input);
    if (!btn) throw new Error('未找到「搜索」按钮');
    clickEl(btn);
    // 一次搜的单号越多，服务端返回越慢：按数量放宽等待，但别无限等
    var firstWait = Math.max(batch ? 6000 : 4500, Math.min(15000, chunk.length * 160));
    try {
      return await waitRows(qtext, firstWait, chunk);
    } catch (first) {
      if (/没有搜索到结果/.test((first && first.message) || '')) throw first;
      // 按钮点了没反应：在输入框里补一次回车
      setStatus('再次触发搜索…', 'run');
      pressEnter(input);
      return await waitRows(qtext, Math.max(firstWait, 12000), chunk);
    }
  }

  async function runAutomation(query, phase, opts) {
    if (busy) return;
    var silent = !!(opts && opts.silent);
    var requestId = (opts && opts.requestId) || null;
    var tStart = Date.now();
    SILENT = silent;
    busy = true;
    setBusyUi(true);
    try {
      if (phase !== 'b') {
        setStatus('检查「全部订单」筛选…', 'run');
        await putPending({ q: query, ts: Date.now(), phase: 'b', silent: silent, req: requestId });
        var item = findSidebarItem('全部订单');
        if (item && !looksActive(item)) {
          setStatus('切换到「全部订单」…', 'run');
          clickEl(item);
          // 只是换列表时高亮很快就出现；最多等 900ms，别每次都硬等
          await waitFor(function () {
            return looksActive(item);
          }, 900, 100);
        }
      }

      await putPending({ q: query, ts: Date.now(), phase: 'running', silent: silent, req: requestId });

      setStatus('定位搜索框…', 'run');
      if (!findSearchInput()) {
        DOC = (await waitFor(resolveDoc, 8000, 120)) || document;
      }

      var input = findSearchInput();
      if (!input) throw new Error('未找到筛选区（搜索内容输入框），请确认已登录并停留在订单列表页');

      setStatus('确认搜索类型为「物流单号」…', 'run');
      await ensureSearchType('物流单号');

      input = findSearchInput() || input;

      // 批量：先把站点每页条数调到 100（底部分页有 20/50/100/200 挡位），
      // 这样几十个单号一次搜索就能全部拿到，不用分批来回等
      var queries = parseQueries(query);
      var pageSize = detectPageSize() || CHUNK_SIZE;
      if (queries.length > pageSize && pageSize < MAX_QUERIES) {
        var tuned = await ensurePageSize(Math.min(MAX_QUERIES, 100));
        if (tuned) pageSize = tuned;
      }
      var chunks = chunkQueries(queries, pageSize);
      var batch = chunks.length > 1;
      var results = [];
      var seen = {};

      for (var ci = 0; ci < chunks.length; ci++) {
        var chunk = chunks[ci];
        if (batch) {
          setStatus('查询中 ' + (ci + 1) + '/' + chunks.length + ' 批· 已得 ' + results.length + ' 条', 'run');
        } else {
          setStatus('正在搜索…', 'run');
        }

        var rows;
        try {
          rows = await searchChunk(input, chunk, batch);
        } catch (e1) {
          // 批量里某一批全军覆没（含「暂无数据」）不算失败，记到未查到即可
          if (!batch) throw e1;
          continue;
        }

        for (var i = 0; i < rows.length; i++) {
          var rowEl = rows[i];
          var text = rowEl.innerText || rowEl.textContent || '';
          var token = '';
          for (var tk = 0; tk < chunk.length; tk++) {
            if (text.indexOf(chunk[tk]) >= 0) {
              token = chunk[tk];
              break;
            }
          }
          var centerEl = findCenterBlock(rowEl);
          var flagEl = null;
          try {
            flagEl = rowEl.querySelector('.custom-flag-icon');
          } catch (e) {}
          var r = window.HallaParse.parseRowText(text, token || chunk[0], {
            centerBlockText: centerEl ? centerEl.textContent : '',
            flag: flagEl ? flagEl.textContent : ''
          });
          var key = (r.logisticsNo || '') + '|' + (r.merchantOrderNo || '');
          if (seen[key]) continue;
          seen[key] = 1;
          r._raw = text;
          results.push(r);
        }

        // 这一批一个都没命中，且还有下一批时，先把输入框恢复成本批内容再继续
        if (!rows.length && ci + 1 < chunks.length) continue;
      }

      var missing = [];
      for (var qi = 0; qi < queries.length; qi++) {
        var qq = queries[qi];
        var found = false;
        for (var rj = 0; rj < results.length; rj++) {
          if (results[rj].logisticsNo === qq || results[rj].merchantOrderNo === qq) {
            found = true;
            break;
          }
          if ((results[rj]._raw || '').indexOf(qq) >= 0) {
            found = true;
            break;
          }
        }
        if (!found) missing.push(qq);
      }

      if (!results.length) {
        throw new Error(
          batch ? '这些单号都没有查到结果，请确认物流单号是否正确' : '未能解析出订单信息'
        );
      }
      lastRaw = results[0]._raw || '';
      renderResults(results, missing);
      var cost = Date.now() - tStart;
      var okMsg = '完成，共 ' + results.length + ' 条';
      if (missing.length) okMsg += '，未查到 ' + missing.length + ' 个';
      setStatus(okMsg + ' · ' + secs(cost) + 's', 'ok');
      if (silent) reportRun(requestId, true, results, null, cost, missing);
      await clearPending();
    } catch (err) {
      var emsg = (err && err.message) || '查询失败';
      console.error('[Haloo POD]', err);
      setStatus(silent ? emsg : emsg + ' · ' + secs(Date.now() - tStart) + 's', 'err');
      if (silent) reportRun(requestId, false, null, emsg, Date.now() - tStart);
      await clearPending();
    } finally {
      busy = false;
      setBusyUi(false);
      SILENT = false;
    }
  }

  /* ============================ 复制 ============================ */

  function copyText(text) {
    return new Promise(function (resolve) {
      var ok = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(
            function () {
              resolve(true);
            },
            function () {
              resolve(fallbackCopy(text));
            }
          );
          return;
        }
      } catch (e) {}
      resolve(fallbackCopy(text));
    });
  }

  function fallbackCopy(text) {
    try {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.left = '-9999px';
      ta.style.top = '0';
      ta.setAttribute('readonly', 'readonly');
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, ta.value.length);
      var ok = document.execCommand('copy');
      document.body.removeChild(ta);
      return ok;
    } catch (e) {
      return false;
    }
  }

  /* ============================ 面板 UI ============================ */

  var CSS = [
    ':host{all:initial}',
    '*{box-sizing:border-box}',
    '.panel{position:fixed;width:376px;max-width:calc(100vw - 24px);background:#fff;border:1px solid #d8e6ff;',
    'border-radius:14px;box-shadow:0 18px 44px rgba(16,72,160,.22),0 2px 6px rgba(16,72,160,.10);',
    'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;',
    'color:#1c2434;overflow:hidden;display:none;flex-direction:column;max-height:78vh;z-index:2147483000}',
    '.head{display:flex;align-items:center;gap:8px;padding:10px 12px;color:#fff;cursor:move;user-select:none;',
    'background:linear-gradient(135deg,#1266e8 0%,#3d8dff 100%)}',
    '.head .logo{width:20px;height:20px;border-radius:6px;background:rgba(255,255,255,.24);',
    'display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700}',
    '.head .title{font-size:13px;font-weight:600;letter-spacing:.4px;flex:1}',
    '.head .x{width:22px;height:22px;border-radius:6px;border:0;background:rgba(255,255,255,.16);',
    'color:#fff;cursor:pointer;font-size:14px;line-height:1;display:flex;align-items:center;justify-content:center;padding:0}',
    '.head .x:hover{background:rgba(255,255,255,.32)}',
    '.body{padding:12px;display:flex;flex-direction:column;gap:10px;overflow:auto}',
    '.search{display:flex;gap:8px;align-items:flex-start}',
    '.search textarea{flex:1;min-width:0;min-height:34px;max-height:96px;resize:none;border:1px solid #cfe0ff;',
    'border-radius:9px;padding:8px 10px;font:13px/1.45 inherit;font-family:inherit;outline:none;background:#f7faff;',
    'color:#1c2434;transition:border-color .15s,box-shadow .15s}',
    '.search textarea::placeholder{color:#a7b4c9}',
    '.search textarea:focus{border-color:#2b7cff;background:#fff;box-shadow:0 0 0 3px rgba(43,124,255,.14)}',
    '.search input{flex:1;min-width:0;height:34px;border:1px solid #cfe0ff;border-radius:9px;padding:0 10px;',
    'font-size:13px;outline:none;background:#f7faff;color:#1c2434;transition:border-color .15s,box-shadow .15s}',
    '.search input::placeholder{color:#a7b4c9}',
    '.search input:focus{border-color:#2b7cff;background:#fff;box-shadow:0 0 0 3px rgba(43,124,255,.14)}',
    '.tools{display:flex;align-items:center;gap:8px;margin-top:-1px}',
    '.tools .ghost{height:26px;padding:0 10px;border:1px solid #cfe0ff;background:#fff;color:#1a6bf0;border-radius:7px;',
    'font-size:11.5px;cursor:pointer;font-family:inherit}',
    '.tools .ghost:hover{background:#eaf2ff}',
    '.tools .ghost:disabled{opacity:.45;cursor:not-allowed;background:#fff;color:#8aa0bf}',
    '.tools .ghost.primary{border-color:#1a6bf0;background:#1a6bf0;color:#fff}',
    '.tools .ghost.primary:hover{filter:brightness(1.06);background:#1a6bf0}',
    '.tools .ghost.primary:disabled{background:#b9cdf0;border-color:#b9cdf0;color:#fff;opacity:1}',
    '.tools .cnt{margin-left:auto;font-size:11px;color:#93a1b7}',
    '.miss{border:1px dashed #ffc9c9;border-radius:10px;padding:8px 10px;background:#fff8f8;font-size:11.5px;color:#a33}',
    '.miss b{color:#d93838}',
    '.miss .nums{margin-top:4px;line-height:1.7;word-break:break-all;color:#6b4040;font-variant-numeric:tabular-nums}',
    '.search button{height:34px;padding:0 16px;border:0;border-radius:9px;flex:none;',
    'background:linear-gradient(135deg,#1266e8,#3d8dff);color:#fff;font-size:13px;font-weight:600;cursor:pointer}',
    '.search button:hover{filter:brightness(1.06)}',
    '.search button:disabled{opacity:.55;cursor:not-allowed;filter:none}',
    '.status{font-size:12px;color:#5b6b86;display:flex;align-items:flex-start;gap:6px;min-height:16px;line-height:1.45}',
    '.status .dot{width:6px;height:6px;border-radius:50%;background:#9fb3cf;flex:none;margin-top:5px}',
    '.status.run .dot{background:#2b7cff;animation:hp 1s infinite}',
    '.status.ok{color:#0b8a4b}.status.ok .dot{background:#0b8a4b}',
    '.status.err{color:#d93838}.status.err .dot{background:#d93838}',
    '@keyframes hp{0%,100%{opacity:1}50%{opacity:.25}}',
    '.results{display:flex;flex-direction:column;gap:10px}',
    '.card{border:1px solid #e3ecff;border-radius:10px;overflow:hidden;background:#fbfdff}',
    '.card-h{display:flex;justify-content:space-between;align-items:center;padding:6px 10px;background:#f0f6ff;',
    'font-size:11px;color:#5b6b86}',
    '.row{display:flex;align-items:center;gap:8px;padding:7px 10px;border-top:1px solid #edf3ff}',
    '.row .k{width:62px;flex:none;font-size:11px;color:#7b8aa5}',
    '.row .v{flex:1;min-width:0;font-size:12.5px;color:#14203a;white-space:nowrap;overflow:hidden;',
    'text-overflow:ellipsis;font-variant-numeric:tabular-nums}',
    '.row .copy{flex:none;height:22px;padding:0 8px;font-size:11px;border-radius:6px;border:1px solid #bcd6ff;',
    'background:#fff;color:#1a6bf0;cursor:pointer;line-height:1}',
    '.row .copy:hover{background:#eaf2ff}',
    '.row .copy.done{background:#1a6bf0;border-color:#1a6bf0;color:#fff}',
    '.row .copy:disabled{opacity:.4;cursor:default}',
    '.empty{font-size:12px;color:#93a1b7;text-align:center;padding:16px 0}',
    '.foot{display:flex;justify-content:space-between;align-items:center;font-size:11px;color:#a2aec2;padding-top:2px}',
    '.foot a{color:#6b8ab8;cursor:pointer;text-decoration:none}',
    '.foot a:hover{color:#1a6bf0}',
    '.diag{display:none;flex-direction:column;gap:5px}',
    '.diag textarea{width:100%;height:130px;resize:vertical;padding:8px;border-radius:8px;border:1px solid #d7e4ff;',
    'background:#f7faff;color:#33415c;outline:none;font:11px/1.5 ui-monospace,Consolas,monospace}',
    '.diag .hint{font-size:11px;color:#93a1b7}'
  ].join('');

  var TEMPLATE = [
    '<div class="head" data-h="drag">',
    '  <div class="logo">查</div>',
    '  <div class="title">订单查询助手</div>',
    '  <button class="x" data-h="close" title="关闭">×</button>',
    '</div>',
    '<div class="body">',
    '  <div class="search">',
    '    <textarea data-h="input" rows="1" placeholder="输入物流单号；多个用逗号/空格/换行分隔，最多 100 个" spellcheck="false" autocomplete="off"></textarea>',
    '    <button data-h="go">查询</button>',
    '  </div>',
    '  <div class="tools">',
    '    <button class="ghost" data-h="import" title="从 txt/csv 里批量导入单号">导入文件</button>',
    '    <button class="ghost primary" data-h="export" disabled title="把当前查询结果导出成 Excel">批量导出 Excel</button>',
    '    <span class="cnt" data-h="count">0 个单号</span>',
    '    <input data-h="file" type="file" accept=".txt,.csv,text/plain" style="display:none">',
    '  </div>',
    '  <div class="status" data-h="status"><span class="dot"></span><span data-h="statusText">输入物流单号后点击查询</span></div>',
    '  <div class="results" data-h="results"><div class="empty">查询结果会显示在这里</div></div>',
    '  <div class="diag" data-h="diag">',
    '    <textarea data-h="diagText" readonly spellcheck="false"></textarea>',
    '    <div class="hint">已生成诊断信息：框内已全选，按 Ctrl+C 复制后发我即可。</div>',
    '  </div>',
    '  <div class="foot"><span>v' + VERSION + ' · Haloo POD</span><a data-h="debug">调试信息</a></div>',
    '</div>'
  ].join('');

  function ensureUI() {
    if (ui) return ui;
    var host = document.createElement('div');
    host.id = HOST_ID;
    host.style.cssText =
      'all:initial;position:fixed;left:0;top:0;width:0;height:0;z-index:2147483000;pointer-events:none;';
    (document.body || document.documentElement).appendChild(host);

    var shadow = host.attachShadow({ mode: 'open' });
    var styled = false;
    try {
      if ('adoptedStyleSheets' in shadow && typeof CSSStyleSheet === 'function') {
        var sheet = new CSSStyleSheet();
        sheet.replaceSync(CSS);
        shadow.adoptedStyleSheets = [sheet];
        styled = true;
      }
    } catch (e) {}
    if (!styled) {
      var style = document.createElement('style');
      style.textContent = CSS;
      shadow.appendChild(style);
    }

    var panel = document.createElement('div');
    panel.className = 'panel';
    panel.innerHTML = TEMPLATE;
    panel.style.pointerEvents = 'auto';
    shadow.appendChild(panel);

    var q = function (sel) {
      return panel.querySelector('[data-h="' + sel + '"]');
    };

    ui = {
      host: host,
      shadow: shadow,
      panel: panel,
      input: q('input'),
      go: q('go'),
      status: q('status'),
      statusText: q('statusText'),
      results: q('results'),
      head: q('drag'),
      close: q('close'),
      debug: q('debug'),
      diag: q('diag'),
      diagText: q('diagText'),
      importBtn: q('import'),
      exportBtn: q('export'),
      count: q('count'),
      file: q('file')
    };

    ui.go.addEventListener('click', onSearchClick);
    ui.input.addEventListener('keydown', function (e) {
      // Enter 直接查；Shift+Enter 换行（批量粘贴时用）
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        onSearchClick();
      }
    });
    ui.input.addEventListener('input', function () {
      autoGrow(ui.input);
      updateCount();
    });
    ui.importBtn.addEventListener('click', function () {
      ui.file.click();
    });
    ui.file.addEventListener('change', function () {
      var f = ui.file.files && ui.file.files[0];
      if (!f) return;
      var reader = new FileReader();
      reader.onload = function () {
        var tokens = parseQueries(reader.result);
        setInputText(tokens.join('\n'));
        if (tokens.length) setStatus('已从「' + f.name + '」导入 ' + tokens.length + ' 个单号，点「查询」开始', 'ok');
        else setStatus('文件里没找到单号：' + f.name, 'err');
      };
      reader.onerror = function () {
        setStatus('读取文件失败：' + f.name, 'err');
      };
      try {
        reader.readAsText(f, 'utf-8');
      } catch (e) {
        setStatus('读取文件失败：' + ((e && e.message) || e), 'err');
      }
      ui.file.value = '';
    });
    ui.exportBtn.addEventListener('click', exportExcel);
    ui.close.addEventListener('click', function () {
      panel.style.display = 'none';
    });
    ui.debug.addEventListener('click', function () {
      var text = buildDiagnostics();
      try {
        console.log(text);
      } catch (e) {}
      if (ui.diag && ui.diagText) {
        ui.diagText.value = text;
        ui.diag.style.display = 'flex';
        try {
          ui.diagText.focus();
          ui.diagText.select();
          ui.diagText.setSelectionRange(0, text.length);
        } catch (e) {}
      }
      setStatus('诊断信息已生成，框内已全选，按 Ctrl+C 复制', 'ok');
      copyText(text);
    });

    makeDraggable(panel, ui.head);
    restorePos(panel);
    return ui;
  }

  function openPanel() {
    var u = ensureUI();
    u.panel.style.display = 'flex';
    setTimeout(function () {
      try {
        u.input.focus();
      } catch (e) {}
    }, 40);
  }

  function togglePanel() {
    var u = ensureUI();
    if (u.panel.style.display === 'none' || !u.panel.style.display) openPanel();
    else u.panel.style.display = 'none';
  }

  function setStatus(msg, kind) {
    if (SILENT || !ui) return;
    ui.status.className = 'status' + (kind ? ' ' + kind : '');
    ui.statusText.textContent = msg;
  }

  function setBusyUi(b) {
    if (SILENT || !ui) return;
    ui.go.disabled = !!b;
    ui.go.textContent = b ? '查询中' : '查询';
  }

  function pad2(n) {
    return (n < 10 ? '0' : '') + n;
  }

  function autoGrow(el) {
    try {
      el.style.height = 'auto';
      var h = el.scrollHeight || 0;
      el.style.height = Math.min(96, Math.max(34, h)) + 'px';
    } catch (e) {}
  }

  function setInputText(v) {
    if (!ui) return;
    ui.input.value = v || '';
    autoGrow(ui.input);
    updateCount();
  }

  function updateCount() {
    if (!ui || !ui.count) return;
    var n = parseQueries(ui.input.value).length;
    ui.count.textContent = n + ' 个单号' + (n >= MAX_QUERIES ? '（上限 ' + MAX_QUERIES + '）' : '');
  }

  function setQuery(q) {
    if (!ui) return;
    var tokens = parseQueries(q);
    setInputText(tokens.length > 1 ? tokens.join('\n') : q || '');
  }

  function renderResults(list, missing) {
    if (SILENT || !ui) return;
    lastResults = list || [];
    if (ui.exportBtn) ui.exportBtn.disabled = !lastResults.length;

    var box = ui.results;
    box.innerHTML = '';

    if (missing && missing.length) {
      var m = document.createElement('div');
      m.className = 'miss';
      var mb = document.createElement('b');
      mb.textContent = '未查到 ' + missing.length + ' 个：';
      var nums = document.createElement('div');
      nums.className = 'nums';
      nums.textContent = missing.join('  ');
      m.appendChild(mb);
      m.appendChild(nums);
      box.appendChild(m);
    }

    if (!list || !list.length) {
      var e = document.createElement('div');
      e.className = 'empty';
      e.textContent = '未解析到结果';
      box.appendChild(e);
      return;
    }
    list.forEach(function (r, idx) {
      var card = document.createElement('div');
      card.className = 'card';

      var head = document.createElement('div');
      head.className = 'card-h';
      var l = document.createElement('span');
      l.textContent = list.length > 1 ? '结果 ' + (idx + 1) + ' / ' + list.length : '查询结果';
      var rr = document.createElement('span');
      rr.textContent = r.center || '';
      head.appendChild(l);
      head.appendChild(rr);
      card.appendChild(head);

      addRow(card, '物流单号', r.logisticsNo);
      addRow(card, '商户订单号', r.merchantOrderNo);
      addRow(card, '创建时间', r.createTime);
      addRow(card, '店铺名称', r.shopName);
      addRow(card, '发货中心', r.center);

      box.appendChild(card);
    });
  }

  function addRow(card, key, value) {
    var row = document.createElement('div');
    row.className = 'row';

    var k = document.createElement('div');
    k.className = 'k';
    k.textContent = key;

    var v = document.createElement('div');
    v.className = 'v';
    v.textContent = value || '—';
    v.title = value || '';

    var btn = document.createElement('button');
    btn.className = 'copy';
    btn.textContent = '复制';
    if (!value) btn.disabled = true;
    btn.addEventListener('click', function () {
      copyText(value || '').then(function (ok) {
        if (!ok) return;
        btn.textContent = '已复制';
        btn.classList.add('done');
        setTimeout(function () {
          btn.textContent = '复制';
          btn.classList.remove('done');
        }, 1200);
      });
    });

    row.appendChild(k);
    row.appendChild(v);
    row.appendChild(btn);
    card.appendChild(row);
  }

  /* -------------------- 导出 Excel -------------------- */

  function downloadBytes(bytes, filename, mime) {
    try {
      var blob = new Blob([bytes], { type: mime });
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url;
      a.download = filename;
      a.style.display = 'none';
      (document.body || document.documentElement).appendChild(a);
      a.click();
      setTimeout(function () {
        try {
          URL.revokeObjectURL(url);
        } catch (e) {}
        if (a.parentNode) a.parentNode.removeChild(a);
      }, 2000);
      return true;
    } catch (e) {
      console.error('[Haloo POD] 导出失败', e);
      return false;
    }
  }

  /** 物流类别（与导出表里的 IF(LEFT(G,2)…) 公式同规则，用来写缓存值） */
  function logisticsCategory(no) {
    var s = String(no || '')
      .toUpperCase()
      .replace(/^\s+/, '');
    var p = s.slice(0, 2);
    if (p === '92' || p === '93') return 'USPS';
    if (p === 'GF') return 'GOFO';
    if (p === 'SW') return 'SwiftX';
    return '';
  }

  function exportExcel() {
    if (!lastResults.length) {
      setStatus('还没有可导出的结果，先查一次', 'err');
      return;
    }
    if (!window.HallaXlsx) {
      setStatus('导出组件未加载，请刷新页面后再试', 'err');
      return;
    }
    // 时间列：电脑本地日期，只到「月.日」（如 12.9）
    var now = new Date();
    var dayStamp = now.getMonth() + 1 + '.' + now.getDate();

    var rows = [];
    for (var i = 0; i < lastResults.length; i++) {
      var r = lastResults[i] || {};
      var rowNo = i + 2; // 第 1 行是表头
      rows.push([
        dayStamp, // A 时间
        r.shopName || '', // B 店铺名称
        '', // C 小组：公司 Sheet5 是隐藏数据，没有权限引用，留空由公司表自己算
        '', // D 运营人员：同上，留空
        r.createTime || '', // E 创建时间
        r.merchantOrderNo || '', // F 商户订单号
        r.logisticsNo || '', // G 物流单号
        {
          f:
            '=IF(LEFT(G' +
            rowNo +
            ',2)="92","USPS",IF(LEFT(G' +
            rowNo +
            ',2)="GF","GOFO",IF(LEFT(G' +
            rowNo +
            ',2)="SW","SwiftX",IF(LEFT(G' +
            rowNo +
            ',2)="93","USPS",""))))',
          v: logisticsCategory(r.logisticsNo)
        }, // H 物流类别
        r.center || '' // I 工厂
      ]);
    }
    var bytes = window.HallaXlsx.build({
      sheetName: '订单',
      headers: [
        '时间',
        '店铺名称',
        '小组',
        '运营人员',
        '创建时间',
        '商户订单号',
        '物流单号',
        '物流类别',
        '工厂'
      ],
      rows: rows
      // 不再附带 Sheet5：小组/运营人员两列留空，公司那边用他们自己的隐藏数据补。
    });
    var d = new Date();
    var stamp =
      d.getFullYear() + pad2(d.getMonth() + 1) + pad2(d.getDate()) + '_' + pad2(d.getHours()) + pad2(d.getMinutes());
    var ok = downloadBytes(
      bytes,
      'HalooPOD订单_' + stamp + '.xlsx',
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    );
    if (ok) setStatus('已导出 ' + rows.length + ' 条到 Excel', 'ok');
    else setStatus('导出失败，请刷新页面后再试', 'err');
  }

  /* -------------------- 拖动 / 位置 -------------------- */

  function savePos(x, y) {
    try {
      localStorage.setItem(POS_KEY, JSON.stringify({ x: x, y: y }));
    } catch (e) {}
  }

  function restorePos(panel) {
    var pos = null;
    try {
      pos = JSON.parse(localStorage.getItem(POS_KEY) || 'null');
    } catch (e) {}
    if (pos && typeof pos.x === 'number' && typeof pos.y === 'number') {
      panel.style.left = Math.max(0, Math.min(pos.x, window.innerWidth - 120)) + 'px';
      panel.style.top = Math.max(0, Math.min(pos.y, window.innerHeight - 60)) + 'px';
      panel.style.right = 'auto';
    } else {
      panel.style.right = '26px';
      panel.style.top = '96px';
    }
  }

  function makeDraggable(panel, handle) {
    var start = null;

    handle.addEventListener('pointerdown', function (e) {
      if (e.button !== 0) return;
      if (e.target.closest('[data-h="close"]')) return;
      var r = panel.getBoundingClientRect();
      panel.style.left = r.left + 'px';
      panel.style.top = r.top + 'px';
      panel.style.right = 'auto';
      start = { x: e.clientX, y: e.clientY, l: r.left, t: r.top, w: r.width, h: r.height };
      try {
        handle.setPointerCapture(e.pointerId);
      } catch (err) {}
      e.preventDefault();
    });

    handle.addEventListener('pointermove', function (e) {
      if (!start) return;
      var x = start.l + (e.clientX - start.x);
      var y = start.t + (e.clientY - start.y);
      x = Math.max(2, Math.min(x, window.innerWidth - start.w - 2));
      y = Math.max(2, Math.min(y, window.innerHeight - 40));
      panel.style.left = x + 'px';
      panel.style.top = y + 'px';
    });

    function end(e) {
      if (!start) return;
      start = null;
      try {
        handle.releasePointerCapture(e.pointerId);
      } catch (err) {}
      savePos(parseFloat(panel.style.left) || 0, parseFloat(panel.style.top) || 0);
    }
    handle.addEventListener('pointerup', end);
    handle.addEventListener('pointercancel', end);
  }

  /* ============================ 交互入口 ============================ */

  function newRequestId() {
    return 'r' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
  }

  async function onSearchClick() {
    if (!ui) return;
    var rawText = ui.input.value;
    var tokens = parseQueries(rawText);
    if (!tokens.length) {
      setStatus('请先输入物流单号', 'err');
      ui.input.focus();
      return;
    }
    if (busy) return;

    var rawCount = String(rawText || '').split(/[\s,，、;；|]+/).filter(function (x) {
      return norm(x).length > 0;
    }).length;
    if (rawCount > MAX_QUERIES) {
      setStatus('单号超过 ' + MAX_QUERIES + ' 个，这次只查前 ' + MAX_QUERIES + ' 个', 'err');
    }
    var q = tokens.join(' ');

    // 当前页就是订单页：直接在这里查（最快，面板也在本页）
    if (isTargetPage()) {
      runAutomation(q, 'start');
      return;
    }

    // 其它页面：交给 background 在订单标签页里静默查询，本页不跳转
    var requestId = newRequestId();
    pendingRequestId = requestId;
    queryStartAt = Date.now();
    busy = true;
    setBusyUi(true);
    setStatus('正在后台订单页查询…', 'run');
    try {
      chrome.runtime.sendMessage({ type: 'HALLA_QUERY', q: q, requestId: requestId }, function () {
        if (chrome.runtime.lastError) {
          var msg = chrome.runtime.lastError.message || '未知错误';
          if (pendingRequestId === requestId) {
            pendingRequestId = null;
            busy = false;
            setBusyUi(false);
            setStatus('后台查询失败：' + msg, 'err');
          }
        }
      });
    } catch (e) {
      pendingRequestId = null;
      busy = false;
      setBusyUi(false);
      setStatus('后台查询失败：' + ((e && e.message) || e), 'err');
      return;
    }
    // 兜底：background 那边如果一直没回话，别让按钮永远卡在「查询中」
    setTimeout(function () {
      if (pendingRequestId === requestId) {
        pendingRequestId = null;
        busy = false;
        setBusyUi(false);
        setStatus('后台查询超时，请确认订单页已登录后重试', 'err');
      }
    }, 75000);
  }

  /* ============================ 启动 ============================ */

  chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
    if (msg && msg.type === 'HALLA_TOGGLE') {
      togglePanel();
      sendResponse({ ok: true });
    } else if (msg && msg.type === 'HALLA_SHOW') {
      openPanel();
      if (msg.q) setQuery(msg.q);
      sendResponse({ ok: true });
      if (msg.run && msg.q) {
        // 兼容旧路径：面板一出现就自动开始查
        setTimeout(function () {
          if (isTargetPage()) runAutomation(msg.q, 'start');
        }, 60);
      }
    } else if (msg && msg.type === 'HALLA_RUN') {
      // background 让本页（订单标签页）静默跑一次查询，结果直接回传，不碰面板
      if (!isTargetPage()) {
        sendResponse({ ok: false, error: '当前标签页不是订单列表页' });
        return false;
      }
      if (busy) {
        sendResponse({ ok: false, error: '订单页正在处理上一个查询，请稍后再试' });
        return false;
      }
      runAutomation(msg.q, 'start', { silent: true, requestId: msg.requestId });
      sendResponse({ ok: true });
    } else if (msg && msg.type === 'HALLA_RESULT') {
      // 后台查询的结果回到本页面板
      if (pendingRequestId && msg.requestId && msg.requestId !== pendingRequestId) {
        sendResponse({ ok: false });
        return false;
      }
      pendingRequestId = null;
      busy = false;
      setBusyUi(false);
      if (msg.ok && msg.rows && msg.rows.length) {
        var total = queryStartAt ? Date.now() - queryStartAt : msg.ms || 0;
        var miss = (msg.missing && msg.missing.length) || 0;
        runStatusOk(msg.rows.length, total, miss);
        renderResults(msg.rows, msg.missing);
      } else {
        setStatus(msg.error || '查询失败', 'err');
      }
      sendResponse({ ok: true });
    }
    return false;
  });

  function runStatusOk(n, ms, missCount) {
    var s = '完成，共 ' + n + ' 条';
    if (missCount) s += '，未查到 ' + missCount + ' 个';
    if (ms) s += ' · ' + secs(ms) + 's';
    setStatus(s, 'ok');
  }

  (async function boot() {
    try {
      var p = await getPending();
      if (!p || !p.q) return;
      if (Date.now() - (p.ts || 0) > 180000) {
        await clearPending();
        return;
      }
      if (!isTargetPage()) return;
      // 后台静默查询在刷新后继续（结果还是要回传给点「查询」的那个页面）
      if (p.silent && p.req) {
        runAutomation(p.q, p.phase === 'b' ? 'b' : 'start', { silent: true, requestId: p.req });
        return;
      }
      openPanel();
      setQuery(p.q);
      if (p.phase === 'running') {
        setStatus('上次查询被页面刷新中断，请重新点击查询', 'err');
        return;
      }
      runAutomation(p.q, p.phase === 'b' ? 'b' : 'start');
    } catch (e) {
      console.error('[Haloo POD] boot', e);
    }
  })();
})();

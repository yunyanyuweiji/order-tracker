/*
 * Haloo POD 订单查询助手 —— 纯文本解析（无 DOM 依赖，可在 Node 中单测）
 * 输入：一行订单卡片/表格行的 innerText，输出 5 个字段。
 */
(function (global) {
  'use strict';

  function norm(s) {
    return String(s == null ? '' : s)
      .replace(/\u00a0/g, ' ')
      .replace(/[ \t\r\n]+/g, ' ')
      .trim();
  }

  function first(text, re) {
    var m = re.exec(text);
    return m && m[1] ? m[1].trim() : '';
  }

  function cleanShop(s) {
    if (!s) return '';
    return s
      .split(/导入|支付|发货|创建|最晚|打印|备注/)
      .join('|')
      .split('|')[0]
      .replace(/[【】\[\]]/g, '')
      .replace(/[，,；;。]+$/, '')
      .trim();
  }

  /**
   * @param {string} rowText 行文本（innerText）
   * @param {string} query   用户输入的物流单号
   * @param {{centerBlockText?:string, flag?:string}} [opts]
   *        flag：行首那个小旗子标签的文字（美东 / 美西 / 美中；只有美西算美西，美中视同美东）
   */
  function parseRowText(rowText, query, opts) {
    var raw = String(rowText == null ? '' : rowText);
    var t = norm(raw);
    var o = opts || {};

    // 1. 物流单号：[9200000000000000000000]（优先取与输入一致的那个）
    var brackets = [];
    var reBr = /\[\s*([0-9A-Za-z]{10,40})\s*\]/g;
    var mb;
    while ((mb = reBr.exec(t))) brackets.push(mb[1]);
    var q = norm(query);
    var logisticsNo =
      brackets.filter(function (x) {
        return x === q;
      })[0] ||
      brackets[0] ||
      first(t, /物流单号\s*[:：]\s*([0-9A-Za-z]{10,40})/) ||
      q;

    // 2. 商户订单号：商户订单号:DEMO-00000000000000000000
    var merchantOrderNo = first(t, /商户订单号\s*[:：]?\s*([A-Za-z0-9_-]{6,})/);

    // 3. 创建时间：创建: 2026-10-30 21:56:46
    var createTime = first(
      t,
      /创\s*建\s*[:：]?\s*(\d{4}-\d{1,2}-\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)/
    );

    // 4. 店铺名称：【 TEMU本土 -美国站 : DEMO SHOP 】
    var shopName = cleanShop(
      first(t, /TEMU\s*本土\s*[-－—]\s*美国站\s*[:：]\s*([^】\]\n]+)/i) ||
      first(t, /美国站\s*[:：]\s*([^】\]\n]+)/)
    );

    // 5. 地区：只有两种情况 —— 美西 / 美东。
    //    只要没看到「美西」字样，一律算美东（POD 里美中其实也归美东，旗子的「美中」不作数）。
    var flag = norm(o.flag || '');
    var centerSeg = first(t, /发货中心\s*[:：]\s*([^\n【】\[\]]{0,120})/);
    var centerBlock = norm(o.centerBlockText || '');
    var center = /美西/.test(flag) || /美西/.test(centerSeg) || /美西/.test(centerBlock) ? '美西' : '美东';

    return {
      logisticsNo: logisticsNo,
      merchantOrderNo: merchantOrderNo,
      createTime: createTime,
      shopName: shopName,
      center: center,
      centerRaw: centerSeg || centerBlock,
      raw: raw
    };
  }

  var api = { parseRowText: parseRowText, norm: norm };
  global.HallaParse = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);

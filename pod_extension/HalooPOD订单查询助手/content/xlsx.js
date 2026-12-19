/*
 * Haloo POD 订单查询助手 —— 极简 xlsx 生成器
 *
 * 不引第三方库：自己拼一个「只存不压」的 zip（xlsx 本质就是 zip + 几个 xml）。
 * 只做表格需要的最小子集：一行表头（蓝底白字、冻结首行、自动筛选）+ 若干文本单元格。
 * 所有值都按 inlineStr 写入，避免 Excel 把长数字物流单号变成科学计数法。
 *
 * 用法：
 *   var bytes = window.HallaXlsx.build({
 *     sheetName: '订单',
 *     headers: ['序号', '物流单号', ...],
 *     rows: [['1', '9261...', ...], ...],
 *     widths: [6, 22, ...]
 *   });   // -> Uint8Array
 */
(function (root) {
  'use strict';

  /* ------------------------------ CRC32 ------------------------------ */

  var CRC_TABLE = (function () {
    var table = new Int32Array(256);
    for (var n = 0; n < 256; n++) {
      var c = n;
      for (var k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      table[n] = c;
    }
    return table;
  })();

  function crc32(bytes) {
    var c = 0xffffffff;
    for (var i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  }

  /* ------------------------------ 编码 ------------------------------ */

  function utf8(str) {
    str = String(str == null ? '' : str);
    if (typeof TextEncoder === 'function') return new TextEncoder().encode(str);
    var out = [];
    for (var i = 0; i < str.length; i++) {
      var c = str.charCodeAt(i);
      if (c < 0x80) out.push(c);
      else if (c < 0x800) out.push(0xc0 | (c >> 6), 0x80 | (c & 63));
      else if (c >= 0xd800 && c <= 0xdbff && i + 1 < str.length) {
        var c2 = str.charCodeAt(++i);
        var cp = 0x10000 + ((c - 0xd800) << 10) + (c2 - 0xdc00);
        out.push(0xf0 | (cp >> 18), 0x80 | ((cp >> 12) & 63), 0x80 | ((cp >> 6) & 63), 0x80 | (cp & 63));
      } else out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
    }
    return new Uint8Array(out);
  }

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, '');
  }

  /** 1 -> A, 27 -> AA */
  function colName(n) {
    var s = '';
    while (n > 0) {
      var m = (n - 1) % 26;
      s = String.fromCharCode(65 + m) + s;
      n = Math.floor((n - 1) / 26);
    }
    return s;
  }

  /* ------------------------------ zip ------------------------------ */

  function dosStamp(d) {
    var time = ((d.getHours() & 31) << 11) | ((d.getMinutes() & 63) << 5) | ((d.getSeconds() / 2) & 31);
    var date = (((d.getFullYear() - 1980) & 127) << 9) | (((d.getMonth() + 1) & 15) << 5) | (d.getDate() & 31);
    return { time: time & 0xffff, date: date & 0xffff };
  }

  /** files: [{name, data:Uint8Array}] -> Uint8Array（store，不压缩） */
  function zip(files, when) {
    var stamp = dosStamp(when || new Date());
    var parts = [];
    var central = [];
    var offset = 0;

    for (var i = 0; i < files.length; i++) {
      var nameBytes = utf8(files[i].name);
      var data = files[i].data;
      var crc = crc32(data);

      var head = new Uint8Array(30 + nameBytes.length);
      var hd = new DataView(head.buffer);
      hd.setUint32(0, 0x04034b50, true);
      hd.setUint16(4, 20, true); // version needed
      hd.setUint16(6, 0x0800, true); // UTF-8 文件名
      hd.setUint16(8, 0, true); // store
      hd.setUint16(10, stamp.time, true);
      hd.setUint16(12, stamp.date, true);
      hd.setUint32(14, crc, true);
      hd.setUint32(18, data.length, true);
      hd.setUint32(22, data.length, true);
      hd.setUint16(26, nameBytes.length, true);
      hd.setUint16(28, 0, true);
      head.set(nameBytes, 30);
      parts.push(head, data);

      var cd = new Uint8Array(46 + nameBytes.length);
      var cv = new DataView(cd.buffer);
      cv.setUint32(0, 0x02014b50, true);
      cv.setUint16(4, 20, true); // made by
      cv.setUint16(6, 20, true); // needed
      cv.setUint16(8, 0x0800, true);
      cv.setUint16(10, 0, true);
      cv.setUint16(12, stamp.time, true);
      cv.setUint16(14, stamp.date, true);
      cv.setUint32(16, crc, true);
      cv.setUint32(20, data.length, true);
      cv.setUint32(24, data.length, true);
      cv.setUint16(28, nameBytes.length, true);
      cv.setUint16(30, 0, true); // extra
      cv.setUint16(32, 0, true); // comment
      cv.setUint16(34, 0, true); // disk
      cv.setUint16(36, 0, true); // internal attrs
      cv.setUint32(38, 0, true); // external attrs
      cv.setUint32(42, offset, true);
      cd.set(nameBytes, 46);
      central.push(cd);

      offset += head.length + data.length;
    }

    var cdSize = 0;
    for (var j = 0; j < central.length; j++) cdSize += central[j].length;

    var eocd = new Uint8Array(22);
    var ev = new DataView(eocd.buffer);
    ev.setUint32(0, 0x06054b50, true);
    ev.setUint16(4, 0, true);
    ev.setUint16(6, 0, true);
    ev.setUint16(8, files.length, true);
    ev.setUint16(10, files.length, true);
    ev.setUint32(12, cdSize, true);
    ev.setUint32(16, offset, true);
    ev.setUint16(20, 0, true);

    var total = offset + cdSize + eocd.length;
    var out = new Uint8Array(total);
    var pos = 0;
    for (var a = 0; a < parts.length; a++) {
      out.set(parts[a], pos);
      pos += parts[a].length;
    }
    for (var b = 0; b < central.length; b++) {
      out.set(central[b], pos);
      pos += central[b].length;
    }
    out.set(eocd, pos);
    return out;
  }

  /* ------------------------------ xlsx 各部分 ------------------------------ */

  function stylesXml() {
    return (
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
      '<fonts count="2">' +
      '<font><sz val="11"/><color theme="1"/><name val="宋体"/><family val="3"/></font>' +
      '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="宋体"/><family val="3"/></font>' +
      '</fonts>' +
      '<fills count="3">' +
      '<fill><patternFill patternType="none"/></fill>' +
      '<fill><patternFill patternType="gray125"/></fill>' +
      '<fill><patternFill patternType="solid"><fgColor rgb="FF1266E8"/><bgColor indexed="64"/></patternFill></fill>' +
      '</fills>' +
      '<borders count="2">' +
      '<border><left/><right/><top/><bottom/><diagonal/></border>' +
      '<border>' +
      '<left style="thin"><color rgb="FFD8E6FF"/></left>' +
      '<right style="thin"><color rgb="FFD8E6FF"/></right>' +
      '<top style="thin"><color rgb="FFD8E6FF"/></top>' +
      '<bottom style="thin"><color rgb="FFD8E6FF"/></bottom>' +
      '<diagonal/>' +
      '</border>' +
      '</borders>' +
      '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
      '<cellXfs count="3">' +
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>' +
      '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">' +
      '<alignment horizontal="center" vertical="center"/></xf>' +
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">' +
      '<alignment horizontal="center" vertical="center" wrapText="0"/></xf>' +
      '</cellXfs>' +
      '<cellStyles count="1"><cellStyle name="常规" xfId="0" builtinId="0"/></cellStyles>' +
      '</styleSheet>'
    );
  }

  function sheetXml(sheet) {
    var headers = sheet.headers || [];
    var rows = sheet.rows || [];
    var colCount = headers.length || (rows[0] ? rows[0].length : 1);
    var lastCol = colName(colCount);
    var lastRow = rows.length + 1;

    var widths = sheet.widths || [];
    var cols = '<cols>';
    for (var w = 1; w <= colCount; w++) {
      var width = widths[w - 1] || 14;
      cols += '<col min="' + w + '" max="' + w + '" width="' + width + '" customWidth="1"/>';
    }
    cols += '</cols>';

    var body = '';

    var head = '<row r="1" ht="24" customHeight="1">';
    for (var h = 1; h <= colCount; h++) {
      head +=
        '<c r="' + colName(h) + '1" s="1" t="inlineStr"><is><t xml:space="preserve">' +
        esc(headers[h - 1] || '') +
        '</t></is></c>';
    }
    head += '</row>';
    body += head;

    for (var r = 0; r < rows.length; r++) {
      var rowNo = r + 2;
      var cells = '';
      for (var c = 1; c <= colCount; c++) {
        var val = rows[r][c - 1];
        var ref = colName(c) + rowNo;
        if (val && typeof val === 'object' && typeof val.f === 'string') {
          // 公式单元格：{ f: '=XLOOKUP(...)' }，打开时由 Excel/WPS 计算。
          // 可选 v：预先算好的结果，写进 <v> 作为缓存值，这样复制/粘贴时不会出现「0」或空白。
          var formula = '<f>' + esc(val.f.replace(/^=/, '')) + '</f>';
          if (val.v == null || val.v === '') {
            cells += '<c r="' + ref + '" s="2">' + formula + '</c>';
          } else {
            var isErr = /^#/.test(String(val.v));
            cells +=
              '<c r="' + ref + '" s="2" t="' + (isErr ? 'e' : 'str') + '">' +
              formula +
              '<v>' + esc(String(val.v)) + '</v></c>';
          }
        } else {
          cells +=
            '<c r="' + ref + '" s="2" t="inlineStr"><is><t xml:space="preserve">' +
            esc(val == null ? '' : val) +
            '</t></is></c>';
        }
      }
      body += '<row r="' + rowNo + '">' + cells + '</row>';
    }

    return (
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
      '<dimension ref="A1:' + lastCol + Math.max(1, lastRow) + '"/>' +
      '<sheetViews><sheetView tabSelected="1" workbookViewId="0">' +
      '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>' +
      '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/>' +
      '</sheetView></sheetViews>' +
      '<sheetFormatPr defaultRowHeight="18"/>' +
      cols +
      '<sheetData>' + body + '</sheetData>' +
      '<autoFilter ref="A1:' + lastCol + '1"/>' +
      '<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>' +
      '</worksheet>'
    );
  }

  function workbookXml(sheetNames) {
    var names = sheetNames || ['订单'];
    var body = '';
    for (var i = 0; i < names.length; i++) {
      body +=
        '<sheet name="' + esc(names[i]) + '" sheetId="' + (i + 1) + '" r:id="rId' + (i + 1) + '"/>';
    }
    return (
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" ' +
      'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">' +
      '<sheets>' + body + '</sheets>' +
      '<calcPr calcId="0" fullCalcOnLoad="1"/>' +
      '</workbook>'
    );
  }

  /** 只有 A1 空格子的空工作表（例如公式要引用的 Sheet5） */
  function emptySheetXml() {
    return (
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
      '<dimension ref="A1"/>' +
      '<sheetData/>' +
      '<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>' +
      '</worksheet>'
    );
  }

  function contentTypesXml(sheetCount) {
    var out =
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
      '<Default Extension="xml" ContentType="application/xml"/>' +
      '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
      '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>';
    for (var i = 1; i <= sheetCount; i++) {
      out +=
        '<Override PartName="/xl/worksheets/sheet' + i +
        '.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>';
    }
    return out + '</Types>';
  }

  var ROOT_RELS =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
    '</Relationships>';

  function workbookRelsXml(sheetCount) {
    var out =
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">';
    for (var i = 1; i <= sheetCount; i++) {
      out +=
        '<Relationship Id="rId' + i +
        '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet' + i + '.xml"/>';
    }
    out +=
      '<Relationship Id="rId' + (sheetCount + 1) +
      '" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>';
    return out + '</Relationships>';
  }

  /** 按内容估个列宽（中文按 2 个字符算） */
  function autoWidths(headers, rows, max) {
    var cap = max || 40;
    var widths = [];
    for (var i = 0; i < headers.length; i++) {
      var best = visualLen(headers[i]);
      for (var r = 0; r < rows.length; r++) {
        var l = visualLen(rows[r][i]);
        if (l > best) best = l;
      }
      widths.push(Math.min(cap, Math.max(8, best + 4)));
    }
    return widths;
  }

  function visualLen(v) {
    if (v && typeof v === 'object') return 0; // 公式单元格不参与算列宽
    var s = String(v == null ? '' : v);
    var n = 0;
    for (var i = 0; i < s.length; i++) n += s.charCodeAt(i) > 255 ? 2 : 1;
    return n;
  }

  function build(sheet) {
    sheet = sheet || {};
    var headers = sheet.headers || [];
    var rows = sheet.rows || [];
    var widths = sheet.widths || autoWidths(headers, rows);

    var mainName = sheet.sheetName || '订单';
    var extraNames = sheet.extraSheets || [];
    var sheetNames = [mainName].concat(extraNames);
    var sheetCount = sheetNames.length;

    var files = [
      { name: '[Content_Types].xml', data: utf8(contentTypesXml(sheetCount)) },
      { name: '_rels/.rels', data: utf8(ROOT_RELS) },
      { name: 'xl/workbook.xml', data: utf8(workbookXml(sheetNames)) },
      { name: 'xl/_rels/workbook.xml.rels', data: utf8(workbookRelsXml(sheetCount)) },
      { name: 'xl/styles.xml', data: utf8(stylesXml()) },
      {
        name: 'xl/worksheets/sheet1.xml',
        data: utf8(sheetXml({ headers: headers, rows: rows, widths: widths }))
      }
    ];
    for (var i = 0; i < extraNames.length; i++) {
      files.push({ name: 'xl/worksheets/sheet' + (i + 2) + '.xml', data: utf8(emptySheetXml()) });
    }
    return zip(files, sheet.date);
  }

  var api = { build: build, crc32: crc32, zip: zip, utf8: utf8, colName: colName };
  root.HallaXlsx = api;
  if (typeof module === 'object' && module && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : this);

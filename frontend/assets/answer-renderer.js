/* Shared rendering for stored, streaming and completed answers. */
(function () {
  "use strict";

  function compactLegacyFinancialTables(root) {
    var foldedTables = [];
    root.querySelectorAll("table").forEach(function (table) {
      var headers = Array.from(table.querySelectorAll("thead th"), function (cell) { return cell.textContent.trim(); });
      if (headers[0] !== "财年" || headers[1] !== "数据期间" || headers[2] !== "指标" || !["金额", "结果"].includes(headers[3])) return;
      var records = Array.from(table.querySelectorAll("tbody tr"), function (row) {
        return Array.from(row.cells, function (cell) { return cell.textContent.trim(); });
      });
      if (!records.length || records.some(function (row) { return row.length !== headers.length; })) return;
      var periods = Array.from(new Set(records.map(function (row) { return row[0]; })));
      var metrics = Array.from(new Set(records.map(function (row) { return row[2]; })));
      var pairs = new Set(records.map(function (row) { return JSON.stringify([row[0], row[2]]); }));
      if (records.length !== periods.length * metrics.length || pairs.size !== records.length) return;
      var matrix = document.createElement("table");
      var head = matrix.createTHead().insertRow();
      ["指标"].concat(periods.map(function (period) { return period.replace(/^截至 /, "").replace(/ 的财年$/, ""); })).forEach(function (label) {
        var th = document.createElement("th"); th.textContent = label; head.appendChild(th);
      });
      var body = matrix.createTBody();
      metrics.forEach(function (metric) {
        var metricRecords = records.filter(function (item) { return item[2] === metric; });
        var money = headers[3] === "金额" && metricRecords.every(function (item) { return /^-?[\d,]+(?:\.\d+)? USD$/.test(item[3]); });
        var divisor = money && metricRecords.every(function (item) { return Math.abs(Number(item[3].replace(/,| USD/g, ""))) >= 100000000; }) ? 100000000 : 1;
        var row = body.insertRow(); row.insertCell().textContent = metric + (divisor > 1 ? "（亿美元）" : "");
        periods.forEach(function (period) {
          var record = records.find(function (item) { return item[0] === period && item[2] === metric; });
          row.insertCell().textContent = divisor > 1 ? (Number(record[3].replace(/,| USD/g, "")) / divisor).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : record[3];
        });
      });
      var details = document.createElement("details");
      var summary = document.createElement("summary");
      summary.textContent = headers[3] === "金额" ? "财年区间与原始来源" : "计算依据与来源";
      details.appendChild(summary);
      table.replaceWith(matrix);
      details.appendChild(table);
      foldedTables.push(details);
    });
    if (foldedTables.length) {
      var combined = document.createElement("details");
      var label = document.createElement("summary"); label.textContent = "计算依据与来源";
      combined.appendChild(label);
      foldedTables.forEach(function (details) {
        var heading = document.createElement("h4"); heading.textContent = details.firstChild.textContent;
        combined.appendChild(heading); combined.appendChild(details.querySelector("table"));
      });
      root.appendChild(combined);
    }
    var sourceDetails = root.querySelector("details");
    if (sourceDetails) {
      Array.from(root.children).forEach(function (child) {
        if (child.tagName !== "P") return;
        var text = child.textContent.trim();
        var metadata = text.match(/^请求最近 (\d+) 个财年；实际展示 (\d+) 个财年。披露截止日：(\d{4}-\d{2}-\d{2})。$/);
        if (metadata) {
          sourceDetails.appendChild(child.cloneNode(true));
          child.textContent = "披露截至 " + metadata[3] + " · 展示 " + metadata[2] + " 个财年 · 表头为财年截止日";
        } else if (/^(按财年实际起止日期展示|基期 \d{4}-)/.test(text)) {
          sourceDetails.appendChild(child);
        }
      });
    }
  }

  function render(element, markdown, citations) {
    if (!window.marked || !window.DOMPurify) {
      element.textContent = markdown;
      return;
    }
    element.innerHTML = DOMPurify.sanitize(marked.parse(markdown || "", { gfm: true, breaks: true }), {
      ALLOWED_TAGS: ["p", "br", "strong", "em", "del", "a", "ul", "ol", "li", "blockquote", "pre", "code", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "table", "thead", "tbody", "tr", "th", "td", "details", "summary", "sup", "sub"],
      ALLOWED_ATTR: ["href", "title", "start", "colspan", "rowspan"],
      ALLOW_DATA_ATTR: false,
    });
    compactLegacyFinancialTables(element);
    // Stored answers from the earlier formatter used plain text section labels.
    Array.from(element.children).forEach(function (child) {
      if (child.tagName === "P" && /^(?:[A-Z0-9.-]+ 年度财务分析|基础指标|计算指标)$/.test(child.textContent.trim())) {
        var heading = document.createElement(child.textContent.includes("年度财务") ? "h2" : "h3");
        heading.textContent = child.textContent; child.replaceWith(heading);
      }
    });
    element.querySelectorAll("a").forEach(function (link) {
      var href = link.getAttribute("href") || "";
      if (!/^(?:https?:\/\/|mailto:|#)/i.test(href)) { link.removeAttribute("href"); return; }
      if (/^https?:\/\//i.test(href)) {
        link.target = "_blank"; link.rel = "noopener noreferrer";
        if (link.textContent.trim() === href) {
          try { var host = new URL(href).hostname; link.textContent = /(^|\.)sec\.gov$/.test(host) ? "SEC 公告" : host; link.title = href; } catch (_) {}
        }
      }
    });
    element.querySelectorAll("table").forEach(function (table) {
      var wrapper = document.createElement("div");
      wrapper.className = "table-scroll";
      wrapper.tabIndex = 0;
      wrapper.setAttribute("role", "region");
      wrapper.setAttribute("aria-label", "数据表格，可横向滚动");
      table.replaceWith(wrapper); wrapper.appendChild(table);
    });
    var ids = new Set((citations || []).map(function (cite) { return String(cite.id); }));
    if (!ids.size) return;
    var walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    var nodes = [];
    while (walker.nextNode()) {
      if (!walker.currentNode.parentElement.closest("a, code, pre, button")) nodes.push(walker.currentNode);
    }
    nodes.forEach(function (node) {
      var text = node.textContent, pattern = /\[(\d+)\]/g, match, start = 0;
      var fragment = document.createDocumentFragment();
      while ((match = pattern.exec(text))) {
        if (!ids.has(match[1])) continue;
        fragment.appendChild(document.createTextNode(text.slice(start, match.index)));
        var badge = document.createElement("button");
        badge.type = "button"; badge.className = "cite-badge";
        badge.dataset.cite = match[1]; badge.textContent = match[0];
        badge.title = "查看来源 " + match[1]; fragment.appendChild(badge);
        start = pattern.lastIndex;
      }
      if (start) { fragment.appendChild(document.createTextNode(text.slice(start))); node.replaceWith(fragment); }
    });
  }

  window.DeepSearchMarkdown = Object.freeze({ render: render });
})();

/*
 * A small Markdown renderer for the status UI.
 *
 * Agent notes are written by the model, so the input is untrusted. Every piece
 * of source text is HTML-escaped; the only markup that reaches the page is the
 * fixed set of tags this file emits. Raw HTML in the source is shown as text,
 * links are limited to http(s) and mailto, and images become plain links so
 * that rendering never fetches anything.
 *
 * Written by hand on purpose: the UI's CSP is `script-src 'self'` and the
 * project carries no runtime dependencies.
 */
(function (root) {
  "use strict";

  // Separates stashed inline HTML from text. Stripped from the input first.
  const MARK = "\u0000";

  const FENCE = /^ {0,3}(`{3,}|~{3,})/;
  const HEADING = /^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$/;
  const RULE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
  const QUOTE = /^ {0,3}> ?(.*)$/;
  const ITEM = /^( *)([-*+]|\d{1,9}[.)])(?:([ \t]+)(.*))?$/;
  const TABLE_DELIMITER = /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/;

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // A URL holding a stash marker would have HTML restored into its attribute.
  function safeHref(url) {
    const href = String(url || "").trim();
    return /^(?:https?:\/\/|mailto:)[^\s\u0000]+$/i.test(href) ? href : "";
  }

  function anchor(url, labelHtml) {
    const href = safeHref(url);
    if (!href) return labelHtml;
    return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${labelHtml}</a>`;
  }

  function count(text, ch) {
    return text.split(ch).length - 1;
  }

  // Bare URLs swallow the punctuation that ends a sentence; give it back.
  function trimUrl(url) {
    let end = url.length;
    for (;;) {
      const last = url[end - 1];
      if (/[.,;:!?'"*_~]/.test(last)) {
        end -= 1;
      } else if (last === ")" && count(url.slice(0, end), "(") < count(url.slice(0, end), ")")) {
        end -= 1;
      } else {
        return [url.slice(0, end), url.slice(end)];
      }
    }
  }

  function emphasis(html) {
    return html
      .replace(/\*\*\*(?=\S)([\s\S]*?\S)\*\*\*/g, "<strong><em>$1</em></strong>")
      .replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|\W)__(?=\S)([\s\S]*?\S)__(?!\w)/g, "$1<strong>$2</strong>")
      .replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>")
      .replace(/\*(?=[^\s*])([^*]*?[^\s*])\*/g, "<em>$1</em>")
      .replace(/(^|\W)_(?=[^\s_])([^_]*?[^\s_])_(?!\w)/g, "$1<em>$2</em>");
  }

  // Returns escaped HTML in which finished fragments (code, links) are
  // replaced by MARK<index>MARK references into `stash`.
  function inline(text, stash, links) {
    const hold = (html) => `${MARK}${stash.push(html) - 1}${MARK}`;
    let out = String(text);

    // Code spans go first so nothing inside them is touched. A backtick after
    // a backslash is an escaped literal and cannot open one.
    out = out.replace(/(?<![`\\])(`+)(?!`)([\s\S]*?[^`])\1(?!`)/g, (_, ticks, body) => {
      let code = body.replace(/\n/g, " ");
      if (/^ [\s\S]* $/.test(code) && code.trim()) code = code.slice(1, -1);
      return hold(`<code>${esc(code)}</code>`);
    });
    out = out.replace(/\\([!"#$%&'()*+,\-./:;<=>?@[\\\]^_`{|}~])/g, (_, ch) => hold(esc(ch)));

    // URLs never span a stash marker: a code span or autolink inside a link
    // destination wins, as in CommonMark, and the text stays text.
    if (links) {
      out = out.replace(/<((?:https?:\/\/|mailto:)[^\s<>\u0000]+)>/gi, (_, url) => hold(anchor(url, esc(url))));
      out = out.replace(
        /(!?)\[((?:[^[\]]|\[[^[\]]*\])*)\]\(\s*<?([^\s()<>\u0000]*(?:\([^\s()<>\u0000]*\)[^\s()<>\u0000]*)*)>?(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)/g,
        (_, bang, label, url) => hold(anchor(url, inline(label, stash, false))),
      );
      out = out.replace(/\bhttps?:\/\/[^\s<>\u0000]+/gi, (match) => {
        const [url, tail] = trimUrl(match);
        return hold(anchor(url, esc(url))) + tail;
      });
    }

    return emphasis(esc(out));
  }

  function renderInline(text) {
    const stash = [];
    const html = inline(text, stash, true);
    const restore = (s) => s.replace(/\u0000(\d+)\u0000/g, (_, i) => restore(stash[Number(i)]));
    return restore(html).replace(/\n/g, "<br>");
  }

  function indentOf(line) {
    return line.match(/^ */)[0].length;
  }

  function isOrdered(marker) {
    return /\d/.test(marker);
  }

  function closesFence(line, fence) {
    const m = line.match(/^ {0,3}(`{3,}|~{3,})[ \t]*$/);
    return Boolean(m) && m[1][0] === fence[0] && m[1].length >= fence.length;
  }

  function interruptsText(line) {
    return FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line);
  }

  function splitRow(line) {
    let row = line.trim();
    if (row.startsWith("|")) row = row.slice(1);
    if (row.endsWith("|") && !row.endsWith("\\|")) row = row.slice(0, -1);
    const cells = [];
    let cell = "";
    for (let k = 0; k < row.length; k += 1) {
      if (row[k] === "\\" && row[k + 1] === "|") {
        cell += "|";
        k += 1;
      } else if (row[k] === "|") {
        cells.push(cell.trim());
        cell = "";
      } else {
        cell += row[k];
      }
    }
    cells.push(cell.trim());
    return cells;
  }

  function startsTable(lines, i) {
    const head = lines[i];
    const rule = lines[i + 1];
    return (
      head.includes("|") &&
      rule !== undefined &&
      rule.includes("|") &&
      TABLE_DELIMITER.test(rule) &&
      splitRow(head).length === splitRow(rule).length
    );
  }

  function table(lines, i, out) {
    const head = splitRow(lines[i]);
    const align = splitRow(lines[i + 1]).map((spec) => {
      if (spec.startsWith(":") && spec.endsWith(":")) return "center";
      if (spec.endsWith(":")) return "right";
      if (spec.startsWith(":")) return "left";
      return "";
    });
    const cell = (tag, text, col) => {
      const style = align[col] ? ` style="text-align:${align[col]}"` : "";
      return `<${tag}${style}>${renderInline(text)}</${tag}>`;
    };
    const rows = [];
    i += 2;
    while (i < lines.length && lines[i].trim() && lines[i].includes("|") && !interruptsText(lines[i])) {
      const cells = splitRow(lines[i]);
      rows.push(`<tr>${head.map((_, col) => cell("td", cells[col] || "", col)).join("")}</tr>`);
      i += 1;
    }
    out.push(
      `<div class="md-table"><table><thead><tr>${head.map((text, col) => cell("th", text, col)).join("")}</tr></thead>` +
        `<tbody>${rows.join("")}</tbody></table></div>`,
    );
    return i;
  }

  function list(lines, i, out) {
    const first = ITEM.exec(lines[i]);
    const ordered = isOrdered(first[2]);
    const items = [];
    let loose = false;
    let item = null;
    let afterBlank = false;

    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) {
        let next = i + 1;
        while (next < lines.length && !lines[next].trim()) next += 1;
        if (next >= lines.length) break;
        const m = ITEM.exec(lines[next]);
        const sibling = m && indentOf(lines[next]) < item.offset && isOrdered(m[2]) === ordered;
        if (!sibling && indentOf(lines[next]) < item.offset) break;
        afterBlank = true;
        i = next;
        continue;
      }

      const indent = indentOf(line);
      const m = ITEM.exec(line);
      if (item === null || (indent < item.offset && m)) {
        if (item !== null && (RULE.test(line) || isOrdered(m[2]) !== ordered)) break;
        if (afterBlank) loose = true;
        const gap = m[3] ? Math.min(m[3].length, 4) : 1;
        item = { lines: [m[4] || ""], offset: indent + m[2].length + gap };
        items.push(item);
      } else if (indent >= item.offset) {
        if (afterBlank) {
          item.lines.push("");
          loose = true;
        }
        item.lines.push(line.slice(item.offset));
      } else if (!afterBlank && !interruptsText(line)) {
        item.lines.push(line.trim());
      } else {
        break;
      }
      afterBlank = false;
      i += 1;
    }

    const tag = ordered ? "ol" : "ul";
    const start = ordered ? parseInt(first[2], 10) : 1;
    const startAttr = ordered && start !== 1 ? ` start="${start}"` : "";
    const body = items.map((it) => `<li>${blocks(it.lines, !loose)}</li>`).join("");
    out.push(`<${tag}${startAttr}>${body}</${tag}>`);
    return i;
  }

  function blocks(lines, tight) {
    const out = [];
    let para = [];
    const flush = () => {
      if (!para.length) return;
      const html = renderInline(para.join("\n"));
      out.push(tight ? html : `<p>${html}</p>`);
      para = [];
    };

    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      let m;
      if (!line.trim()) {
        flush();
        i += 1;
      } else if ((m = FENCE.exec(line))) {
        flush();
        const body = [];
        i += 1;
        while (i < lines.length && !closesFence(lines[i], m[1])) {
          body.push(lines[i]);
          i += 1;
        }
        i += 1;
        out.push(`<pre><code>${esc(body.join("\n"))}</code></pre>`);
      } else if ((m = HEADING.exec(line))) {
        flush();
        const level = m[1].length;
        out.push(`<h${level}>${renderInline(m[2] || "")}</h${level}>`);
        i += 1;
      } else if (RULE.test(line)) {
        flush();
        out.push("<hr>");
        i += 1;
      } else if (QUOTE.test(line)) {
        flush();
        const inner = [];
        while (i < lines.length && (m = QUOTE.exec(lines[i]))) {
          inner.push(m[1]);
          i += 1;
        }
        out.push(`<blockquote>${blocks(inner, false)}</blockquote>`);
      } else if (
        (m = ITEM.exec(line)) &&
        (!para.length || (m[4] && (!isOrdered(m[2]) || parseInt(m[2], 10) === 1)))
      ) {
        flush();
        i = list(lines, i, out);
      } else if (startsTable(lines, i)) {
        flush();
        i = table(lines, i, out);
      } else {
        para.push(line.trim());
        i += 1;
      }
    }
    flush();
    return out.join("\n");
  }

  function render(source) {
    const text = String(source ?? "")
      .replace(/\r\n?/g, "\n")
      .replace(/\u0000/g, "\uFFFD")
      .replace(/\t/g, "    ");
    return blocks(text.split("\n"), false);
  }

  const api = { render };
  if (typeof module === "object" && module && module.exports) module.exports = api;
  root.SadocMarkdown = api;
})(typeof globalThis !== "undefined" ? globalThis : this);

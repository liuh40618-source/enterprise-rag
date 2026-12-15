function renderCitations(bubble, slot, sources) {
  const box = document.createElement('details');
  box.className = 'sources';
  const heading = document.createElement('summary');
  box.append(heading);
  const entries = new Map();
  for (const source of sources) {
    const row = document.createElement('details');
    const title = document.createElement('summary');
    const location = [source.kb_name, source.filename];
    if (source.page) location.push(`第 ${source.page} 页`);
    if (source.ocr) location.push('OCR 识别');
    if (source.sheet) location.push(`${source.sheet} · 第 ${source.row} 行`);
    location.push(`分块 ${source.ordinal + 1}`);
    if (source.char_start != null) location.push(`第 ${source.char_start + 1} 至 ${source.char_end} 字符`);
    title.textContent = `[${source.index}] ${location.filter(Boolean).join(' · ')}`;
    const text = document.createElement('blockquote');
    text.textContent = source.excerpt;
    row.append(title, text);
    entries.set(`[${source.index}]`, row);
    box.append(row);
  }
  if (sources.length) slot.append(box);
  const used = new Set();
  const parts = bubble.textContent.split(/(\[\d+\])/g);
  bubble.replaceChildren();
  for (const part of parts) {
    const row = entries.get(part);
    if (!row) {
      bubble.append(/^\[\d+\]$/.test(part) ? `${part}（引用无效）` : part);
      continue;
    }
    used.add(part);
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'cite';
    button.textContent = part;
    button.title = row.firstChild.textContent;
    button.onclick = () => {
      box.open = true;
      for (const item of entries.values()) item.open = item === row;
      row.firstChild.focus({preventScroll:true});
      row.scrollIntoView({block:'nearest'});
    };
    bubble.append(button);
  }
  heading.textContent = `已引用 ${used.size} 条 · 召回 ${sources.length} 条`;
  for (const key of [...used].reverse()) heading.after(entries.get(key));
}

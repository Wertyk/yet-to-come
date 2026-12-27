export function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) {
    node.dir = 'auto';
    node.textContent = text;
  }
  if (cls) node.className = cls;
  return node;
}

export function details(label, ...children) {
  const node = el('details');
  node.append(el('summary', label), ...children);
  return node;
}

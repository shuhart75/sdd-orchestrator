'use strict';
const markdownElements = new Set([
  'A','BLOCKQUOTE','BR','CODE','DEL','EM','H1','H2','H3','H4','H5','H6','HR','INPUT',
  'LI','OL','P','PRE','STRONG','TABLE','TBODY','TD','TH','THEAD','TR','UL',
]);
const markdownParser = globalThis.marked && new marked.Marked({breaks:true});
if (markdownParser) {
  markdownParser.use({renderer:{
    html(token) {
      const literal = document.createElement('span');
      literal.textContent = token.text;
      return literal.innerHTML;
    },
    image(token) {
      const literal = document.createElement('span');
      literal.textContent = token.text;
      return literal.innerHTML;
    },
  }});
}

// Parse in an inert template and copy only the elements and attributes we render.
function markdownContent(text) {
  const output = document.createElement('div');
  output.className = 'markdown';
  try {
    const template = document.createElement('template');
    template.innerHTML = markdownParser.parse(text);
    function append(source, destination) {
      for (const child of source.childNodes) {
        if (child.nodeType === Node.TEXT_NODE) {
          destination.append(child.textContent);
        } else if (markdownElements.has(child.tagName)) {
          const element = document.createElement(child.tagName.toLowerCase());
          if (child.tagName === 'A') {
            const href = child.getAttribute('href');
            let address;
            try { address = new URL(href); } catch {}
            if (address && ['https:', 'http:'].includes(address.protocol)) {
              element.href = address.href;
              element.target = '_blank';
              element.rel = 'noopener noreferrer';
            }
          } else if (child.tagName === 'INPUT') {
            element.type = 'checkbox';
            element.checked = child.hasAttribute('checked');
            element.disabled = true;
          } else if (child.tagName === 'OL' && /^\d+$/.test(child.getAttribute('start'))) {
            element.setAttribute('start', child.getAttribute('start'));
          }
          append(child, element);
          destination.append(element);
        }
      }
    }
    append(template.content, output);
  } catch {
    output.classList.add('task-text');
    output.textContent = text;
  }
  return output;
}

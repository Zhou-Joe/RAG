const svg = (tag, attrs) => {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
  return el;
};

export class GraphMinimap {
  constructor(element, center) {
    this.element = element;
    this.lines = svg('g', {class: 'kl-mini-lines'});
    this.dots = svg('g', {});
    this.viewport = svg('rect', {class: 'kl-mini-viewport', rx: 5, 'vector-effect': 'non-scaling-stroke'});
    element.append(this.lines, this.dots, this.viewport);
    const navigate = event => {
      const matrix = element.getScreenCTM();
      if (!matrix || !this.bounds) return;
      const point = new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse());
      center(point.x, point.y);
    };
    element.addEventListener('pointerdown', event => {
      if (event.button !== 0 || !event.isPrimary) return;
      event.preventDefault();
      element.setPointerCapture(event.pointerId);
      navigate(event);
    });
    element.addEventListener('pointermove', event => {
      if (element.hasPointerCapture(event.pointerId)) navigate(event);
    });
  }
  setData(nodes, links) {
    this.lines.replaceChildren();
    this.dots.replaceChildren();
    this.edges = links.map(link => {
      const line = svg('line', {'vector-effect': 'non-scaling-stroke'});
      this.lines.append(line);
      return {link, line};
    });
    this.nodes = nodes.map(node => {
      const dot = svg('circle', {class: node.category === 'business' ? 'kl-mini-business' : 'kl-mini-manual'});
      this.dots.append(dot);
      return {node, dot};
    });
  }
  update(positions, sizes, bounds) {
    this.bounds = bounds;
    if (!bounds) return;
    const pad = Math.max(44, Math.max(bounds.width, bounds.height) * .09);
    this.element.setAttribute('viewBox', [bounds.x - pad, bounds.y - pad, bounds.width + 2*pad, bounds.height + 2*pad].join(' '));
    const centers = new Map();
    for (const {node, dot} of this.nodes) {
      const p = positions.get(node.slug), r = sizes.get(node.slug) / 2;
      const x = p.x + r, y = p.y + r;
      centers.set(node.slug, {x, y});
      dot.setAttribute('cx', x); dot.setAttribute('cy', y);
      dot.setAttribute('r', Math.max(r*.64, Math.max(bounds.width,bounds.height)/120));
    }
    for (const {link, line} of this.edges) {
      const a = centers.get(link.left), b = centers.get(link.right);
      if (!a || !b) continue;
      line.setAttribute('x1', a.x); line.setAttribute('y1', a.y);
      line.setAttribute('x2', b.x); line.setAttribute('y2', b.y);
    }
  }
  setCamera(camera, width, height) {
    if (!this.bounds) return;
    // Intersect the real camera with the map's viewBox so an all-graph view still has a visible frame.
    const box = this.element.viewBox.baseVal, inset = box.width / 125;
    const x = Math.max(box.x + inset, -camera.x / camera.zoom), y = Math.max(box.y + inset, -camera.y / camera.zoom);
    const right = Math.min(box.x + box.width - inset, (width - camera.x) / camera.zoom);
    const bottom = Math.min(box.y + box.height - inset, (height - camera.y) / camera.zoom);
    this.viewport.setAttribute('x', x); this.viewport.setAttribute('y', y);
    this.viewport.setAttribute('width', Math.max(0, right-x)); this.viewport.setAttribute('height', Math.max(0, bottom-y));
  }
}

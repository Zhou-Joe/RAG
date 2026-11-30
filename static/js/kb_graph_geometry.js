export function bubbleDiameter(item) {
  const raw=Number(item.category==='business' ? item.record_count : item.document_count),count=Number.isFinite(raw) ? Math.max(0,raw) : 0;
  return Math.round(136+Math.min(96,Math.log10(1+count)*28));
}

const TAU = 2 * Math.PI;

function distances(slug, adjacent) {
  const distance = new Map([[slug, 0]]), queue = [slug];
  for (let i = 0; i < queue.length; i++) {
    const at = queue[i];
    for (const next of adjacent.get(at)) if (!distance.has(next)) {
      distance.set(next, distance.get(at) + 1);
      queue.push(next);
    }
  }
  return distance;
}

// Keep graph hubs central. Approximate eccentricity breaks degree ties on paths and cycles.
function componentLayout(group, adjacent, sizes) {
  const spacing = Math.max(...group.map(slug => sizes.get(slug))) + 92;
  const positions = new Map();
  function place(slug, x, y) {
    const r = sizes.get(slug) / 2;
    positions.set(slug, {x: x - r, y: y - r});
  }
  if (group.every(slug => !adjacent.get(slug).size)) {
    const columns = Math.max(1, Math.ceil(Math.sqrt(group.length * 1.45)));
    group.forEach((slug, i) => place(slug, i % columns * spacing, Math.floor(i / columns) * spacing));
    return positions;
  }
  const farthest = map => Array.from(map.keys()).at(-1);
  const fromEnd = distances(farthest(distances(group[0], adjacent)), adjacent);
  const otherEnd = distances(farthest(fromEnd), adjacent);
  const radius = slug => Math.max(fromEnd.get(slug), otherEnd.get(slug));
  const hub = [...group].sort((a, b) => adjacent.get(b).size - adjacent.get(a).size || radius(a) - radius(b) || a.localeCompare(b))[0];
  place(hub, 0, 0);
  if (group.length === 2) {
    place(group.find(slug => slug !== hub), spacing * 1.62, spacing * .13);
    return positions;
  }
  const seen = new Set([hub]), angles = new Map([[hub, 0]]);
  let parents = [hub], ringRadius = 0;
  while (parents.length) {
    const next = [], parentsOf = [];
    for (const parent of parents) {
      for (const child of adjacent.get(parent)) if (!seen.has(child)) {
        next.push(child);
        parentsOf.push(parent);
        seen.add(child);
      }
    }
    if (!next.length) break;
    const step = TAU / next.length;
    // Rotate a ring towards its parents, retaining enough arc length for every node.
    let x = 0, y = 0;
    for (let i = 0; i < next.length; i++) {
      const difference = angles.get(parentsOf[i]) - step * i;
      x += Math.cos(difference); y += Math.sin(difference);
    }
    const offset = parents[0] === hub ? -.24 : Math.atan2(y, x);
    const clearance = next.length > 1 ? spacing / (2 * Math.sin(step / 2)) : 0;
    ringRadius = Math.max(ringRadius + spacing, clearance);
    next.forEach((slug, i) => {
      const angle = offset + step * i;
      angles.set(slug, angle);
      place(slug, Math.cos(angle) * ringRadius, Math.sin(angle) * ringRadius);
    });
    parents = next;
  }
  return positions;
}

export function graphBounds(positions, sizes, slugs = positions.keys()) {
  let x = Infinity, y = Infinity, right = -Infinity, bottom = -Infinity;
  for (const slug of slugs) {
    const p = positions.get(slug);
    if (!p) continue;
    const diameter = sizes.get(slug);
    x = Math.min(x, p.x); y = Math.min(y, p.y);
    right = Math.max(right, p.x + diameter); bottom = Math.max(bottom, p.y + diameter);
  }
  return Number.isFinite(x) ? {x, y, width: right - x, height: bottom - y} : null;
}

export function initialBubblePositions(nodes, components, links = []) {
  const sizes = new Map(nodes.map(item => [item.slug, bubbleDiameter(item)]));
  const adjacent = new Map(nodes.map(item => [item.slug, new Set()]));
  for (const {left, right} of links) if (left !== right && adjacent.has(left) && adjacent.has(right)) {
    adjacent.get(left).add(right); adjacent.get(right).add(left);
  }
  // Walk neighbors in stable order even if server edge insertion order changed.
  for (const [slug, neighbors] of adjacent) adjacent.set(slug, new Set([...neighbors].sort()));
  const groups = [], singles = [];
  for (const component of components) {
    const group = component.filter(slug => sizes.has(slug)).sort();
    if (group.length === 1) singles.push(group[0]);
    else if (group.length) groups.push(group);
  }
  groups.sort((a, b) => b.length - a.length || a[0].localeCompare(b[0]));
  if (singles.length) groups.push(singles.sort());
  const islands = groups.map(group => {
    const positions = componentLayout(group, adjacent, sizes);
    return {positions, bounds: graphBounds(positions, sizes)};
  });
  const gap = 130;
  const area = islands.reduce((sum, {bounds}) => sum + (bounds.width + gap) * (bounds.height + gap), 0);
  const maxWidth = Math.max(650, Math.sqrt(area * 1.65), ...islands.map(island => island.bounds.width));
  const result = new Map();
  let x = 55, y = 55, rowHeight = 0;
  for (const {positions, bounds} of islands) {
    if (x > 55 && x - 55 + bounds.width > maxWidth) {
      x = 55; y += rowHeight + gap; rowHeight = 0;
    }
    for (const [slug, point] of positions) result.set(slug, {x: x + point.x - bounds.x, y: y + point.y - bounds.y});
    x += bounds.width + gap;
    rowHeight = Math.max(rowHeight, bounds.height);
  }
  return result;
}

export function wireGeometry(a, b, index = 0, obstacles = []) {
  const ra = (a.size || 160) / 2, rb = (b.size || 160) / 2;
  const ax = a.x + ra, ay = a.y + ra, bx = b.x + rb, by = b.y + rb;
  const distance = Math.hypot(bx - ax, by - ay) || 1;
  const ux = (bx - ax) / distance, uy = (by - ay) / distance;
  const clearance = Math.max(0, Math.min(2, (distance - ra - rb) / 4));
  const start = {x: ax + ux * (ra + clearance), y: ay + uy * (ra + clearance)};
  const end = {x: bx - ux * (rb + clearance), y: by - uy * (rb + clearance)};
  const chord = distance - ra - rb - 2 * clearance;
  const defaultBend = (index % 2 ? 1 : -1) * Math.min(34, Math.max(0, chord) * .15);
  let bend = defaultBend;
  if (chord > 0 && obstacles.length) {
    // At t the curve's perpendicular offset is 3t(1-t) × bend. Reserve the bends
    // that would take it through each node, then choose the nearest clear bend.
    const forbidden = [];
    for (const obstacle of obstacles) {
      const radius = obstacle.size / 2, dx = obstacle.x + radius - start.x, dy = obstacle.y + radius - start.y;
      const along = dx * ux + dy * uy, across = dy * ux - dx * uy, padding = radius + 12;
      if (along <= 0 || along >= chord) continue;
      let low = Infinity, high = -Infinity;
      for (const offset of [-.94, -.65, -.32, 0, .32, .65, .94]) {
        const t = (along + offset * padding) / chord;
        if (t <= .02 || t >= .98) continue;
        const factor = 3 * t * (1 - t), half = padding * Math.sqrt(1 - offset ** 2);
        low = Math.min(low, (across - half) / factor);
        high = Math.max(high, (across + half) / factor);
      }
      if (low <= high) forbidden.push([low, high]);
    }
    forbidden.sort((a, b) => a[0] - b[0]);
    for (let i = 0; i < forbidden.length; i++) {
      const low = forbidden[i][0];
      let high = forbidden[i][1];
      while (i + 1 < forbidden.length && forbidden[i + 1][0] <= high) high = Math.max(high, forbidden[++i][1]);
      if (bend >= low && bend <= high) {
        bend = defaultBend - low < high - defaultBend ? low - 1 : high + 1;
        break;
      }
    }
    // When a node is dragged on top of an endpoint there may be no short clear route.
    const limit = Math.max(150, Math.min(500, chord));
    bend = Math.max(-limit, Math.min(limit, bend));
  }
  const c1 = {x: start.x + (end.x - start.x) / 3 - uy * bend, y: start.y + (end.y - start.y) / 3 + ux * bend};
  const c2 = {x: end.x - (end.x - start.x) / 3 - uy * bend, y: end.y - (end.y - start.y) / 3 + ux * bend};
  return {d: `M${start.x},${start.y} C${c1.x},${c1.y} ${c2.x},${c2.y} ${end.x},${end.y}`,
    point(t) {
      const s = 1 - t;
      return {x: s**3 * start.x + 3*s*s*t * c1.x + 3*s*t*t * c2.x + t**3 * end.x,
              y: s**3 * start.y + 3*s*s*t * c1.y + 3*s*t*t * c2.y + t**3 * end.y};
    }};
}

// Screen-space occupancy: node bounds reserve space first, then higher-priority labels choose a clear point on their line.
export function placeEdgeLabels(candidates, obstacles, viewport) {
  const cells = new Map(), visible = new Map(), cellSize = 68;
  function tiles(box) {
    const keys = [];
    for (let x = Math.floor(box.x / cellSize); x <= Math.floor((box.x + box.w) / cellSize); x++)
      for (let y = Math.floor(box.y / cellSize); y <= Math.floor((box.y + box.h) / cellSize); y++) keys.push(x + ',' + y);
    return keys;
  }
  function reserve(box) {
    for (const key of tiles(box)) {
      if (!cells.has(key)) cells.set(key, []);
      cells.get(key).push(box);
    }
  }
  for (const box of obstacles) reserve(box);
  for (const candidate of [...candidates].sort((a, b) => b.priority - a.priority || a.id - b.id)) {
    for (const point of candidate.points) {
      const box = {x: point.x - candidate.width / 2 - 3, y: point.y - 12, w: candidate.width + 6, h: 24};
      if (box.x < 3 || box.y < 3 || box.x + box.w > viewport.width - 3 || box.y + box.h > viewport.height - 3) continue;
      const collides = tiles(box).some(key => cells.get(key)?.some(b => box.x < b.x + b.w && box.x + box.w > b.x && box.y < b.y + b.h && box.y + box.h > b.y));
      if (!collides) { reserve(box); visible.set(candidate.id, point); break; }
    }
  }
  return visible;
}

export function connectionAttraction(positions,links,connection,preferredSource,sizes=new Map()) {
  const degree=new Map();for(const link of links)for(const slug of [link.left,link.right])degree.set(slug,(degree.get(slug)||0)+1);
  const a=connection.left,b=connection.right,da=degree.get(a)||0,db=degree.get(b)||0;
  const lighter=da===db ? ([a,b].includes(preferredSource) ? preferredSource : a) : da<db ? a : b;
  const heavier=lighter===a ? b : a,from=positions.get(lighter),hub=positions.get(heavier);if(!from||!hub)return null;
  const lightRadius=(sizes.get(lighter)||160)/2,hubRadius=(sizes.get(heavier)||160)/2;
  const lightCenter={x:from.x+lightRadius,y:from.y+lightRadius},hubCenter={x:hub.x+hubRadius,y:hub.y+hubRadius};
  const radius=lightRadius+hubRadius+35+Math.min(35,(degree.get(heavier)||0)*4),distance=Math.hypot(lightCenter.x-hubCenter.x,lightCenter.y-hubCenter.y);
  if(distance<=radius+22)return {lighter,heavier,target:{...from},degree};
  const angle=Math.atan2(lightCenter.y-hubCenter.y,lightCenter.x-hubCenter.x),ideal={x:hubCenter.x+Math.cos(angle)*radius-lightRadius,y:hubCenter.y+Math.sin(angle)*radius-lightRadius};
  let target=null,best=Infinity;
  for(const extra of [0,75,150])for(let step=0;step<12;step++) {
    const candidateAngle=angle+step*Math.PI/6,candidate={x:hubCenter.x+Math.cos(candidateAngle)*(radius+extra)-lightRadius,y:hubCenter.y+Math.sin(candidateAngle)*(radius+extra)-lightRadius};
    if(candidate.x<25||candidate.y<25)continue;
    let score=extra+Math.hypot(candidate.x-ideal.x,candidate.y-ideal.y)*.3;
    for(const [slug,point] of positions)if(slug!==lighter&&slug!==heavier){const r=(sizes.get(slug)||160)/2;
      score+=Math.max(0,lightRadius+r+30-Math.hypot(candidate.x+lightRadius-point.x-r,candidate.y+lightRadius-point.y-r))**2*30;}
    if(score<best){best=score;target=candidate;}
  }
  return {lighter,heavier,target:target||{...from},degree};
}

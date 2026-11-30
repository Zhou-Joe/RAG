const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const helpers=import('data:text/javascript;base64,'+fs.readFileSync(path.join(__dirname,'../../static/js/kb_connections.js')).toString('base64'));
const canvasHelpers=import('data:text/javascript;base64,'+fs.readFileSync(path.join(__dirname,'../../static/js/kb_graph_geometry.js')).toString('base64'));

test('many-to-many connections form clusters across categories, retaining isolated KBs',async()=>{
  const {connectedComponents}=await helpers;
  const nodes=['manual','data','reports','other'].map(slug=>({slug}));
  assert.deepEqual(connectedComponents(nodes,[{left:'manual',right:'data'},{left:'reports',right:'manual'}]),[['manual','data','reports'],['other']]);
});

test('the bubble canvas includes every KB and leaves space for connection handles',async()=>{
  const {initialBubblePositions}=await canvasHelpers;
  const nodes=Array.from({length:32},(_,index)=>({slug:'kb-'+index}));
  const positions=initialBubblePositions(nodes,[nodes.slice(0,25).map(n=>n.slug),...nodes.slice(25).map(n=>[n.slug])]);
  assert.equal(positions.size,32);
  for(const p of positions.values()){assert.ok(p.x>=25&&p.y>=25);assert.ok(Number.isFinite(p.x)&&Number.isFinite(p.y));}
  const points=[...positions.values()];
  for(let a=0;a<points.length;a++)for(let b=a+1;b<points.length;b++)assert.ok(Math.hypot(points[a].x-points[b].x,points[a].y-points[b].y)>=190);
});

test('the less connected KB moves toward the hub, independent of drag direction',async()=>{
  const {connectionAttraction}=await canvasHelpers;
  const positions=new Map([['hub',{x:400,y:300}],['light',{x:1200,y:700}],['b',{x:100,y:100}],['c',{x:100,y:500}]]);
  const connection={left:'hub',right:'light'},links=[{left:'hub',right:'b'},{left:'hub',right:'c'},connection];
  const result=connectionAttraction(positions,links,connection,'hub');
  assert.equal(result.lighter,'light');assert.equal(result.heavier,'hub');
  const hub=positions.get('hub');
  assert.ok(Math.hypot(result.target.x-hub.x,result.target.y-hub.y)<400);
  assert.deepEqual(positions.get('hub'),{x:400,y:300});
});

test('bubble size follows the right volume metric, stays bounded, and wires touch the actual sizes',async()=>{
  const {bubbleDiameter,wireGeometry}=await canvasHelpers;
  const small=bubbleDiameter({category:'manual',document_count:1,record_count:90000});
  const medium=bubbleDiameter({category:'manual',document_count:50});
  const large=bubbleDiameter({category:'business',record_count:5000,document_count:1});
  assert.ok(small<medium&&medium<large);assert.ok(large<=232);
  assert.equal(bubbleDiameter({category:'business',record_count:0}),136);
  const a={x:50,y:100,size:small},b={x:450,y:250,size:large};
  const path=wireGeometry(a,b).d,coordinates=path.match(/[-+]?(?:\d*\.)?\d+(?:e[-+]?\d+)?/gi).map(Number);
  assert.ok(Math.abs(Math.hypot(coordinates[0]-a.x-small/2,coordinates[1]-a.y-small/2)-(small/2+2))<.01);
  assert.ok(Math.abs(Math.hypot(coordinates.at(-2)-b.x-large/2,coordinates.at(-1)-b.y-large/2)-(large/2+2))<.01);
  assert.notEqual(path,wireGeometry({...a,x:100},b).d);
});

test('an equal-degree pair moves the dragged KB and avoids a third bubble',async()=>{
  const {connectionAttraction,wireGeometry}=await canvasHelpers;
  const positions=new Map([['a',{x:100,y:300}],['b',{x:1000,y:300}],['obstacle',{x:800,y:300}]]);
  const link={left:'a',right:'b'},result=connectionAttraction(positions,[link],link,'a');
  assert.equal(result.lighter,'a');assert.equal(result.heavier,'b');
  assert.ok(Math.hypot(result.target.x-800,result.target.y-300)>=185);
  assert.ok(!/NaN|Infinity/.test(wireGeometry(result.target,positions.get('b')).d));
});
test('cycles, reversed edges and missing endpoints do not duplicate or invent KBs',async()=>{
  const {connectedComponents}=await helpers;
  const nodes=['a','b','c','d'].map(slug=>({slug}));
  const links=[{left:'a',right:'b'},{left:'b',right:'c'},{left:'c',right:'a'},
    {left:'b',right:'a'},{left:'unknown',right:'d'},{left:'d',right:'d'}];
  assert.deepEqual(connectedComponents(nodes,links),[['a','b','c'],['d']]);
  assert.deepEqual(connectedComponents([],links),[]);
});

test('shortest paths distinguish forward, inverse and symmetric relationships', async () => {
  const {shortestPath} = await helpers;
  const nodes = ['handbook', 'logs', 'report', 'isolated'].map(slug => ({slug}));
  const types = {references: {directed: true}, shared_key: {directed: false}};
  const links = [
    {id: 1, left: 'logs', right: 'handbook', kind: 'references'},
    {id: 2, left: 'logs', right: 'report', kind: 'shared_key'},
    {id: 3, left: 'handbook', right: 'hidden', kind: 'references'},
    {id: 4, left: 'hidden', right: 'isolated', kind: 'references'},
  ];
  const steps = (a, b, directed) => shortestPath(nodes, links, types, a, b, directed)?.map(step => [step.link.id, step.reverse]);
  assert.deepEqual(steps('report', 'handbook', true), [[2, true], [1, false]]);
  assert.equal(steps('handbook', 'report', true), undefined);
  assert.deepEqual(steps('handbook', 'report', false), [[1, true], [2, false]]);
  assert.equal(steps('handbook', 'isolated', false), undefined);
  assert.equal(steps('hidden', 'report', false), undefined);
  links.push({id: 5, left: 'handbook', right: 'report', kind: 'references'});
  assert.deepEqual(steps('handbook', 'report', false), [[5, false]]);
});

test('radial layout puts hubs first, separates hops and survives changing input order', async () => {
  const {initialBubblePositions, bubbleDiameter, graphBounds} = await canvasHelpers;
  const {connectedComponents} = await helpers;
  const nodes = ['hub','a','b','c','d','leaf','solo'].map((slug,i) => ({slug,document_count:i*17}));
  const links = ['a','b','c','d'].map(right => ({left:'hub',right})).concat({left:'a',right:'leaf'});
  const positions = initialBubblePositions(nodes, connectedComponents(nodes, links), links);
  const shuffled = [...nodes].reverse(), reversed = [...links].reverse().map(({left,right}) => ({left:right, right:left}));
  assert.deepEqual(initialBubblePositions(shuffled, connectedComponents(shuffled,reversed), reversed), positions);
  const sizes = new Map(nodes.map(node => [node.slug,bubbleDiameter(node)]));
  const center = slug => { const {x,y}=positions.get(slug),r=sizes.get(slug)/2; return [x+r,y+r]; };
  const distance = (a,b) => { const [ax,ay]=center(a),[bx,by]=center(b); return Math.hypot(ax-bx,ay-by); };
  assert.ok(distance('hub','leaf') > 1.9*distance('hub','a'));
  for (const slug of ['b','c','d']) assert.ok(Math.abs(distance('hub',slug)-distance('hub','a'))<.01);
  const cluster=graphBounds(positions,sizes,['hub','a','b','c','d','leaf']),solo=graphBounds(positions,sizes,['solo']);
  assert.ok(cluster.x+cluster.width < solo.x || cluster.y+cluster.height < solo.y);
});

test('a crowded ring leaves enough clearance for differently sized libraries', async () => {
  const {initialBubblePositions,bubbleDiameter} = await canvasHelpers;
  const nodes=Array.from({length:30},(_,i)=>({slug:'n'+i, category:'business', record_count:i**3}));
  const links=nodes.slice(1).map(item=>({left:nodes[0].slug,right:item.slug}));
  const positions=initialBubblePositions(nodes,[nodes.map(item=>item.slug)],links);
  for(let i=0;i<nodes.length;i++) for(let j=0;j<i;j++){
    const a=positions.get(nodes[i].slug), b=positions.get(nodes[j].slug), ar=bubbleDiameter(nodes[i])/2, br=bubbleDiameter(nodes[j])/2;
    assert.ok(Math.hypot(a.x+ar-b.x-br,a.y+ar-b.y-br)>=ar+br+25);
  }
});

test('a curved wire clears intermediate libraries and keeps its ends attached', async () => {
  const {wireGeometry}=await canvasHelpers;
  const left={x:0,y:40,size:120},right={x:650,y:40,size:120};
  const obstacles=[{x:200,y:70,size:80},{x:350,y:34,size:116}];
  const curve=wireGeometry(left,right,0,obstacles);
  assert.deepEqual(curve.point(0),{x:122,y:100});
  assert.deepEqual(curve.point(1),{x:648,y:100});
  for(const obstacle of obstacles) for(let i=0;i<=100;i++){
    const p=curve.point(i/100),r=obstacle.size/2;
    assert.ok(Math.hypot(p.x-obstacle.x-r,p.y-obstacle.y-r)>r);
  }
});

test('label placement reserves libraries, favors selected links and drops collisions outside the view', async () => {
  const {placeEdgeLabels}=await canvasHelpers;
  const a={x:60,y:50},b={x:150,y:50},c={x:235,y:90},off={x:-4,y:50};
  const candidate=(id,priority,points)=>({id,priority,points,width:38});
  const placed=placeEdgeLabels([candidate(1,1,[a,b,c]),candidate(2,4,[a,b]),candidate(3,1,[b]),candidate(4,2,[off])],
    [{x:50,y:35,w:35,h:34}],{width:275,height:120});
  assert.deepEqual([...placed],[[2,b],[1,c]]);
});

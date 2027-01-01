// A small pixel scene for the Yellow Taxi dataset. Draw once at native resolution.
function taxiSkyline(){
  const canvas=document.createElement('canvas');
  canvas.className='skyline';
  canvas.width=240;
  canvas.height=80;
  canvas.setAttribute('aria-hidden','true');
  const g=canvas.getContext('2d');
  function rect(x,y,w,h,color){
    g.fillStyle=color;
    g.fillRect(x,y,w,h);
  }
  let seed=41;
  function roll(n){
    seed=seed*16807%2147483647;
    return seed%n;
  }
  const dark='#10131b', gold='#ffc735', light='#ffe78b';
  for(let i=0;i<57;i++) rect(roll(240),roll(52),1,1,['#566387','#343e58','#b2b5ba'][roll(3)]);
  for(const [x,y] of [[43,34],[154,11],[213,22],[71,16]]){
    rect(x-1,y,3,1,'#737fa0');
    rect(x,y-1,1,3,'#9babc6');
  }
  // Crescent moon and a few thin, broken bands of cloud.
  for(let y=-6;y<=6;y++)for(let x=-6;x<=6;x++){
    if(x*x+y*y<45&&(x-3)**2+(y+3)**2>37)rect(189+x,14+y,1,1,light);
  }
  for(const [x,y] of [[37,42],[64,27],[135,32],[172,24],[208,38]]){
    rect(x,y,21,1,'#343c55');
    rect(x+7,y-1,8,1,'#343c55');
    rect(x-6,y+2,11,1,'#222c41');
  }
  const layers=[
    ['#242c40','#1a2030','#34405a','#696174'],
    ['#384565','#242c43','#586786','#edaa48'],
    ['#222b41','#151b29','#4e6082','#ffce63']
  ];
  function tower(x,y,w,depth){
    const [face,side,glass,lamp]=layers[depth];
    rect(x,y,w,64-y,face);
    rect(x+w-3,y,3,64-y,side);
    rect(x,y,1,64-y,glass);
    for(let i=x+2;i<x+w-2;i+=3)for(let j=y+2;j<62;j+=3){
      const on=roll(9);
      if(on>2)rect(i,j,1+roll(2),1,on===8?lamp:glass);
    }
  }
  for(let x=12;x<240;x+=7) tower(x,36+roll(20),8+roll(8),0);
  for(const [x,y,w] of [[23,50,11],[40,39,9],[51,46,16],[65,33,12],[82,21,10],
    [92,32,14],[110,27,9],[123,39,15],[145,30,11],[157,39,9],[170,34,10],
    [187,43,13],[205,30,9],[219,40,17]]){
    rect(x+2,y-2,w-5,2,'#303a53');
    tower(x,y,w,1);
  }
  // Stepped crown of the Empire State Building.
  rect(117,1,1,14,'#939ab1');
  rect(117,1,1,1,'#ff9b60');
  rect(116,8,3,8,'#adadc1');
  for(const [x,y,w] of [[114,13,7],[112,17,11],[110,22,15],[108,37,19]])tower(x,y,w,1);
  for(let x=113;x<=121;x+=2)rect(x,19,1,16,x===121?'#fabe4a':'#7381a1');
  rect(113,17,8,1,light);
  rect(114,14,6,1,gold);
  rect(167,20,1,17,'#8e98ab');
  for(let i=0;i<5;i++)rect(167-i,25+i*2,1+i*2,2,i%2?'#475477':'#a2aac0');
  for(let x=5;x<240;x+=11) tower(x,43+roll(14),9+roll(7),2);
  // Suspension cables, piers and lights on the river.
  for(const x of [51,100]){
    rect(x-1,32,5,31,dark);
    rect(x,33,1,29,'#7c869e');
    rect(x+2,33,1,29,'#535f7e');
    rect(x,32,3,2,'#8490ae');
    rect(x+1,31,1,1,gold);
  }
  for(let x=4;x<148;x++){
    const y=49-Math.round(15*((x-28)%49/24.5-1)**2);
    const height=x<28?49-Math.round(15*((x-28)/24)**2):y;
    rect(x,height,1,1,'#8997b6');
    if(x%4===0)rect(x,height+1,1,53-height,'#515e80');
  }
  rect(0,53,154,3,dark);
  rect(0,53,154,1,'#727f9a');
  for(let x=4;x<150;x+=6)rect(x,53,1,1,gold);
  rect(0,62,240,6,'#20283b');
  for(let i=0;i<95;i++)rect(roll(240),62+roll(6),roll(7)+1,1,roll(6)?'#495876':'#d48931');
  rect(0,68,240,1,'#626d85');
  rect(0,69,240,10,dark);
  for(let x=2;x<240;x+=28)rect(x,75,15,1,'#967439');
  // New York cab, drawn in profile.
  g.translate(128,41);
  const amber='#e58a12', ink='#0b0e15';
  rect(-4,33,83,2,ink);
  rect(26,0,13,5,ink);
  rect(27,1,11,3,light);
  for(let x=29;x<37;x+=2)rect(x,2,1,1,ink);
  rect(19,4,27,1,ink);
  for(let i=0;i<10;i++){
    const left=18-i,right=47+Math.floor(i*1.5);
    rect(left-1,5+i,right-left+2,1,ink);
    rect(left,5+i,right-left,1,gold);
    if(i>1){
      rect(left+3,5+i,right-left-6,1,'#131d30');
      rect(left+4,5+i,2,1,'#40516b');
      rect(right-6,5+i,2,1,'#627593');
    }
  }
  rect(31,7,3,8,gold);
  rect(34,7,1,8,ink);
  rect(41,12,4,3,'#2d3b53');
  rect(53,13,4,2,ink);
  rect(1,15,71,16,ink);
  rect(0,18,76,11,ink);
  rect(3,15,64,2,gold);
  rect(2,17,70,10,gold);
  rect(2,16,70,1,light);
  rect(73,20,2,7,amber);
  rect(1,25,73,4,amber);
  rect(2,26,70,1,'#f8ae18');
  rect(23,18,1,10,amber);
  rect(34,17,1,11,amber);
  rect(53,18,1,9,amber);
  for(let i=0;i<14;i++)rect(24+i*2,22+i%2,2,1,ink);
  for(const x of [25,37])rect(x,19,4,1,ink);
  rect(1,19,4,4,'#e34724');
  rect(1,19,3,2,'#ff9970');
  rect(68,19,6,3,'#fffcce');
  rect(70,23,4,1,ink);
  rect(0,26,6,2,'#9b9ba0');
  rect(70,26,6,2,'#cdced4');
  for(const x of [14,61]){
    for(let j=-6;j<=6;j++)for(let i=-6;i<=6;i++){
      const d=i*i+j*j;
      if(d<44)rect(x+i,28+j,1,1,d<3?'#293141':d<9?'#ced1cf':d<16?'#626c83':ink);
    }
  }
  rect(77,20,13,1,'#dfaf42');
  rect(-18,20,16,1,'#995732');
  rect(-11,24,8,1,'#da8042');
  return canvas;
}

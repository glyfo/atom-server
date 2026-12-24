export function attach({root,timeline,start,duration}){timeline.fromTo(root,{scale:1.025,opacity:.7},{scale:1,opacity:1,duration:Math.min(.5,duration),ease:'power2.out'},start)}

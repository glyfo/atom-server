export function attach({root,timeline,start,duration}){timeline.fromTo(root,{xPercent:-7,filter:'blur(5px)'},{xPercent:0,filter:'blur(0px)',duration:Math.min(.25,duration),ease:'power4.out'},start)}

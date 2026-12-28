"""View-dependent materials. Texture alpha holds foil strength, never opacity."""

VERTEX = """#version 330 core
layout(location=0) in vec3 position;
layout(location=1) in vec3 normal;
layout(location=2) in vec2 texcoord;
layout(location=3) in float surface;
uniform mat4 rotation;
uniform vec2 scale;
out vec2 uv;
out vec3 pos, n;
flat out int face;
void main(){
    if(gl_VertexID < 3){
        uv = vec2((gl_VertexID<<1)&2, gl_VertexID&2);
        gl_Position = vec4(2.0*uv-1.0, .999, 1.0);
        face = 3;
    } else {
        pos = mat3(rotation)*position;
        n = mat3(rotation)*normal;
        uv = texcoord;
        face = int(surface);
        float w = 4.0-pos.z;
        gl_Position = vec4(pos.xy*scale*4.0, -pos.z, w);
    }
}
"""

FRAGMENT = """#version 330 core
in vec2 uv;
in vec3 pos, n;
flat in int face;
uniform sampler2D printA, printB;
uniform mat4 rotation;
uniform float gloss;
uniform int material;
out vec4 frag;

float grain(vec2 v){
    vec3 p = fract(vec3(v.xyx)*vec3(.1031,.1030,.0973));
    p += dot(p, p.yzx + 33.33);
    return fract((p.x + p.y)*p.z);
}
float beam(float d, float width){ return exp(-d*d/(width*width)); }
vec3 spectrum(float phase){
    vec3 ramp = abs(fract(phase + vec3(0., 2./3., 1./3.))*6.-3.)-1.;
    return .045+.955*smoothstep(vec3(-.12), vec3(1.08), ramp);
}
void main(){
    if(face==3){
        float d = length((uv-vec2(.5,.63))*vec2(1.26,.95));
        vec3 bg = mix(vec3(.238,.313,.481), vec3(.054,.082,.157), smoothstep(.03,.84,d));
        bg += .013*(grain(gl_FragCoord.xy)-.5);
        bg *= 1.-.27*beam(uv.y-.066,.035)*beam(uv.x-.5,.27);
        frag=vec4(bg,1.); return;
    }
    vec3 N=normalize(n), V=normalize(vec3(0.,0.,4.)-pos);
    vec3 L=normalize(vec3(-.4,.65,1.));
    vec3 H=normalize(L+V), R=reflect(-V,N);
    float spec = pow(max(0.,dot(N,H)),58.);
    float edge = pow(1.-clamp(dot(N,V),0.,1.),3.);
    float bar = beam(R.x+.36*R.y+.14,.022) + .35*beam(R.x+.36*R.y+.09,.09);
    if(face==2){
        float metal = .46 + .2*sin(R.y*8.+R.x*4.) + .34*bar + .13*edge;
        frag = vec4(metal*vec3(.89,.94,1.),1.); return;
    }
    vec4 ink = face==0 ? texture(printA,uv) : texture(printB,uv);
    vec3 color = ink.rgb*(.83+.21*max(0.,dot(N,L)));
    if(material==1){
        // Diffraction axis rotates with the sheet. No clock or screen-space noise.
        vec3 axis=mat3(rotation)*normalize(vec3(.32,1.,0.));
        float incidence = dot(V+L,axis)-.39;
        float field = uv.y+.20*uv.x + .045*sin(uv.x*6.+uv.y*4.);
        float phase = .41-.70*field+1.28*incidence+.59*R.x;
        float shimmer = grain(floor(uv*vec2(1080.,360.)));
        float power = (.52+.42*beam(sin((field+incidence)*3.4),.71))*(.94+.08*shimmer);
        vec3 hue=spectrum(phase);
        float coat = ink.a * power;
        color = mix(color, color * hue + hue*.12, coat);
        color += vec3(.12,.15,.20)*beam(uv.y-.015,.009);
    } else if(material==2 && face==0){
        // Polarized film below the flakes. The illustration has much less coating.
        float rim = smoothstep(.23,.45,length(uv-.5));
        float coat = ink.a * (.56+.44*rim);
        vec3 hue = spectrum(.61+uv.x*.41+uv.y*.73+R.x*.86+R.y*.54);
        color = mix(color,color*(.58+.44*hue)+.19*hue,coat);
        float flake=grain(floor(uv*285.));
        float flash=beam(fract(flake+R.x*.45+R.y*.29)-.5,.048);
        color += coat*((flake-.48)*.33+.56*flash);
        // Facets occupy stable positions. Their highlights cross the print with the view.
        vec2 cell=floor(uv*14.);
        float seed=grain(cell);
        vec2 xy=fract(uv*14.)-.5+.25*(vec2(seed,grain(cell+6.))-.5);
        float glow=beam(fract(seed+.75*R.x+.37*R.y)-.5,.082);
        float rays=beam(xy.x,.020)*beam(xy.y,.188)+beam(xy.y,.021)*beam(xy.x,.16);
        float spark=1.2*beam(length(xy),.057)+.7*rays+.16*beam(length(xy),.22);
        color += coat*glow*spark*(vec3(.96,1.,1.)+.37*hue);
        color += (.075+.24*coat)*beam(length(R.xy-vec2(-.12,.14))-.48,.044)*smoothstep(.1,.5,R.y);
    }
    color += gloss * (.62*spec + .48*bar + .48*edge) * (material==0 ? 1. : .32+.68*ink.a);
    frag=vec4(color,1.);
}
"""

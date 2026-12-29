"""Unlit atlas, diagnostic passes and an approximate daylight view."""
VERTEX = """#version 330 core
layout(location=0) in vec3 pos;
layout(location=1) in vec3 attribute3;
layout(location=2) in vec2 coords;
uniform mat4 camera;
uniform mat4 placement;
uniform int kind;
uniform int level;
uniform int midStart;
uniform int fineStart;
uniform int childStart;
uniform int leafStart;
uniform int quarter;
uniform int start21;
uniform int start22;
flat out int detail;
out vec2 uv;
out vec3 attr;
out vec3 world;
void main() {
    vec4 point = placement * vec4(pos,1.);
    gl_Position = camera * point;
    attr = kind==2 ? mat3(placement)*attribute3 : attribute3;
    world = point.xyz;
    // An older mixed model has no recorded per-vertex provenance.
    int base = gl_VertexID<midStart ? 16 : gl_VertexID<fineStart ? 17 : 18;
    detail = quarter==1 || level==16 ? level : level==18 ? base : (childStart<0 ? 0 :
             gl_VertexID>=start22 ? 22 : gl_VertexID>=start21 ? 21 :
             gl_VertexID>=leafStart ? 20 : gl_VertexID>=childStart ? 19 : base);
    // File contains the top scanline first. OBJ8 t=1 addresses that row.
    uv = kind==2 ? vec2(coords.x,1.-coords.y) : coords;
}
"""

FRAGMENT = """#version 330 core
uniform sampler2D image;
uniform sampler2D lightMap;
uniform int lit;
uniform int kind;
uniform int style;
uniform int imagery;
uniform int handle;
flat in int detail;
uniform vec3 eye;
in vec2 uv;
in vec3 attr;
in vec3 world;
layout(location=0) out vec4 colour;
layout(location=1) out vec4 diagnostic;
const vec3 haze = vec3(.754,.825,.875);
void main() {
    float d = length(world-eye);
    vec3 rgb;
    float fog = smoothstep(0.,8700.,d);
    diagnostic=vec4(0.);
    if (kind==0) {
        vec3 ground = mix(vec3(.355,.397,.365),vec3(.135,.33,.41),attr.x);
        if (imagery==1) {
            vec2 a = abs(uv-.5);
            ground=mix(texture(image,uv).rgb,ground,smoothstep(.465,.5,max(a.x,a.y)));
        } else {
            vec2 p=world.xz/100.;
            vec2 grid=abs(fract(p-.5)-.5)/max(fwidth(p),vec2(.00001));
            ground+=.075*(1.-min(min(grid.x,grid.y),1.));
        }
        rgb=ground;
    } else if (kind==1) {
        rgb=attr;
    } else {
        vec2 texel=uv*vec2(textureSize(image,0));
        float rho=max(length(dFdx(texel)),length(dFdy(texel)));
        float footprint=clamp(log2(max(.00001,rho)),-4.,log2(float(textureSize(image,0).x)));
        float mip=max(0.,footprint);
        // Two bytes for the load id, then the biased log2 isotropic footprint.
        diagnostic=vec4(float(handle&255),float((handle>>8)&255),round((footprint+4.)*16.),float(detail))/255.;
        rgb=texture(image,uv).rgb;
        float shade=.78+.29*max(0.,dot(normalize(attr),normalize(vec3(-.45,.85,.3))));
        if (style==0) rgb*=shade;
        if (style==1) fog=0.;
        if (style==2) {
            vec3 code=detail==0 ? vec3(.65) : detail==16 ? vec3(.95,.5,.21) : detail==17 ? vec3(.95,.79,.24) : detail==18 ? vec3(.15,.65,.95)
                       : detail==19 ? vec3(.19,.83,.55) : detail==20 ? vec3(.85,.42,.91)
                       : detail==21 ? vec3(.97,.30,.47) : vec3(.27,.89,.91);
            rgb=mix(rgb,code,.72)*shade;
        }
        if (style==3) {
            rgb=mix(vec3(.95,.32,.12), vec3(.09,.72,.74), smoothstep(.1,1.,rho));
            rgb=mix(rgb,vec3(.17,.2,.58),min(1.,mip/6.))*shade;
        }
        if (style==4) rgb=.5+.5*normalize(attr);
    }
    // Diagnostic exposure only. No X-Plane street lights, bloom, aircraft
    // lights, weather, auto exposure or tone mapping in this renderer.
    if (style>=5) {
        bool dusk=style==5;
        vec3 ambient=rgb*(dusk?vec3(.47,.45,.48):vec3(.114,.151,.213));
        vec3 lights=vec3(0.);
        if (kind==2 && lit==1 && style!=7)
            lights=texture(lightMap,uv).rgb*(dusk?.65:1.);
        rgb=sqrt(ambient*ambient+lights*lights);
        vec3 sky=dusk?vec3(.30,.34,.44):vec3(.028,.049,.089);
        colour=vec4(mix(rgb,sky,fog),1.);
    } else {
        colour=vec4(mix(rgb,haze,fog),1.);
    }
}
"""

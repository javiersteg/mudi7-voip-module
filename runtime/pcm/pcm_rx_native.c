/* SPDX-License-Identifier: MIT
 * Arithmetic-only RX clock resampling. Mono PCM16, 8 kHz, 160 samples/tick.
 * No device, allocator, libc, filesystem or network access.
 * Build: aarch64-linux-gnu-gcc-14 -O2 -ffreestanding -fno-builtin
 *   -nostdlib -shared -fPIC -Wl,--build-id=none pcm_rx_native.c -o pcm_rx_native.so
 */
typedef unsigned int u32;
typedef long long i64;
#include "pcm_rx_filter.h"
struct rx_state {
    short history[320];
    u32 filled, lost, lag, voiced, noise;
    int noise_level;
    short input_tail[16];
};
static short clip(int v) { return v>32767?32767:v< -32768?-32768:(short)v; }
static void remember(struct rx_state *s, const short *p) {
    for (u32 i=0;i<160;i++) s->history[i]=s->history[i+160];
    for (u32 i=0;i<160;i++) s->history[i+160]=p[i];
    if (s->filled<320) s->filled+=160;
}
static void pitch(struct rx_state *s) {
    double best=0.; u32 lag=40;
    for (u32 d=20;d<=120;d++) {
        double cross=0.,a=1.,b=1.;
        for (u32 i=240;i<320;i++) {
            double x=s->history[i],y=s->history[i-d];
            cross+=x*y; a+=x*x; b+=y*y;
        }
        double score=cross>0?cross*cross/(a*b):0.;
        if (score>best) { best=score;lag=d; }
    }
    s->lag=lag;s->voiced=best>.45;
    int level=0;
    for(u32 i=160;i<320;i++) level+=s->history[i]<0?-s->history[i]:s->history[i];
    s->noise_level=level/160;s->noise=0x4d554449;
}
static int prediction(struct rx_state *s,u32 n) {
    if (n>=640 || !s->filled) return 0;
    int v;
    if (s->voiced) v=s->history[320-s->lag+n%s->lag];
    else {
        s->noise=s->noise*1664525u+1013904223u;
        v=((int)(s->noise>>16)-32768)*s->noise_level/16384;
    }
    /* At most 80 ms concealed; no sustained invented speech or buzzing. */
    int gain=n<160?480:640-(int)n;
    return v*gain/480;
}
u32 mudi_rx_state_size(void) { return sizeof(struct rx_state); }
int mudi_rx_conceal(void *state,short *out) {
    struct rx_state *s=state;
    if (!s||!out||s->filled>320||s->lost>1000000) return -1;
    if(!s->lost) pitch(s);
    for(u32 i=0;i<160;i++) out[i]=clip(prediction(s,s->lost+i));
    int audible=s->lost<640&&s->filled;
    if(s->lost<1000000-160) s->lost+=160;
    return audible;
}
int mudi_rx_render(void *state,const short *in,u32 count,u32 consume,short *out) {
    struct rx_state *s=state;
    if(!s||!in||!out||s->filled>320||consume<152||consume>168||count<consume) return -1;
    for(u32 i=0;i<160;i++) {
        /* A continuous sample position, never a repeated per-frame splice.
         * Eight samples (1 ms) of fixed delay provide all filter lookahead.
         * The previous 16 input samples bridge frame boundaries. At unity
         * rate the integer phase is a bit-exact delayed copy of the input.
         * Position advances exactly consume samples across each frame.
         */
        u32 position=i*consume, phase=position%160;
        int centre=(int)(position/160)-8;
        i64 sum=0;
        for(u32 k=0;k<16;k++) {
            int index=centre+(int)k-7;
            int sample=index<0?s->input_tail[index+16]:in[index];
            sum+=(i64)sample*rx_coefficients[phase][k];
        }
        int v=(int)(sum<0?-((-sum+((i64)1<<29))>>30):((sum+((i64)1<<29))>>30));
        if(s->lost&&i<40) {
            int old=prediction(s,s->lost+i),weight=(int)i+1;
            v=((40-weight)*old+weight*v)/40;
        }
        out[i]=clip(v);
    }
    for(u32 i=0;i<16;i++) s->input_tail[i]=in[consume-16+i];
    s->lost=0;remember(s,out);
    return (int)consume;
}

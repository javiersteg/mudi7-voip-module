/* SPDX-License-Identifier: MIT
 * Stateful mono PCM16 half-band FIR, 8 <-> 16 kHz. No device access.
 * Build: clang --target=aarch64-linux-gnu -nostdlib -shared -fPIC -O2
 *        -fuse-ld=lld pcm_rates_native.c -o pcm_rates_native.so
 */
typedef unsigned int u32;
typedef long long i64;
struct pcm_state { int history[15]; u32 cursor; u32 phase; };
static const int coefficients[15] = {
    -3920719,0,17372341,0,-73456586,0,327434903,538881945,
    327434903,0,-73456586,0,17372341,0,-3920719
};
static short filter(struct pcm_state *s, int sample, int gain)
{
    s->cursor = s->cursor ? s->cursor-1 : 14;
    s->history[s->cursor] = sample;
    i64 sum=0;
    for (u32 i=0;i<15;i++) {
        u32 index=s->cursor+i;
        if (index>=15) index-=15;
        sum+=(i64)s->history[index]*coefficients[i];
    }
    sum*=gain;
    i64 result=sum<0 ? -((-sum+((i64)1<<29))>>30) : (sum+((i64)1<<29))>>30;
    return result>32767 ? 32767 : result< -32768 ? -32768 : (short)result;
}
/* The caller owns a zero-initialized state of at least 68 bytes, input and
 * output arrays. Return sample count, or -1 on invalid scalar arguments. */
int mudi_pcm_convert(void *state, u32 rate, const short *input, u32 count,
                     short *output, u32 capacity)
{
    struct pcm_state *s=state;
    if (!s || !input || !output || (rate!=8000 && rate!=16000) ||
        count>65536 || s->cursor>=15 || s->phase>1 ||
        capacity<(rate==8000 ? count*2 : (count+s->phase)/2)) return -1;
    u32 written=0;
    for (u32 i=0;i<count;i++) {
        if (rate==8000) {
            output[written++]=filter(s,input[i],2);
            output[written++]=filter(s,0,2);
        } else {
            short sample=filter(s,input[i],1);
            s->phase^=1;
            if (!s->phase) output[written++]=sample;
        }
    }
    return (int)written;
}

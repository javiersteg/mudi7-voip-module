/* Read the architectural virtual counter from an owned userspace process.
 * No MMIO, privileged register, kernel hook, or device write is used.
 * Cross build: clang --target=aarch64-linux-gnu -nostdlib -shared -fPIC
 *             -fuse-ld=/absolute/path/ld.lld -O2 qtimer_read.c -o qtimer_read.so
 */
typedef unsigned long long u64;
u64 mudi_counter_ticks(void)
{
    u64 ticks;
    __asm__ volatile("isb; mrs %0, cntvct_el0" : "=r"(ticks) :: "memory");
    return ticks;
}
u64 mudi_counter_frequency(void)
{
    u64 frequency;
    __asm__ volatile("mrs %0, cntfrq_el0" : "=r"(frequency));
    return frequency;
}
u64 mudi_counter_us(void)
{
    u64 frequency = mudi_counter_frequency();
    u64 ticks = mudi_counter_ticks();
    if (!frequency) return 0;
    return (ticks / frequency) * 1000000 +
           ((ticks % frequency) * 1000000) / frequency;
}

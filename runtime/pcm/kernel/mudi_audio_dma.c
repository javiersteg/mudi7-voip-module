// SPDX-License-Identifier: GPL-2.0-only
/* Import an owned qcom,audio DMA-BUF through ordinary Linux DMA APIs.
 * This exposes buffer transport only. It does not grant DSP memory access,
 * execute a DSP module, change a voice graph or enable cellular TX.
 */
#include <linux/module.h>
#include <linux/miscdevice.h>
#include <linux/platform_device.h>
#include <linux/dma-buf.h>
#include <linux/dma-mapping.h>
#include <linux/scatterlist.h>
#include <linux/of.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/mutex.h>

#define MUDI_ABI 1
#define MUDI_DSP_UNVERIFIED 1
#ifdef MUDI_SHARED_BUILD
/* Public Qualcomm audio-ion 5.15 uses this exported API for its reserved
 * audio heap in CONFIG_AUDIO_GPR_DOMAIN_MODEM. The native RG650V Image at
 * offset the stock kernel symbol verifies its seven-argument ABI. Only an imported owned
 * buffer is eligible here; no caller-supplied physical range is accepted.
 */
extern int hyp_assign_phys(phys_addr_t addr, u64 size, int *source_vms,
		int source_nelems, int *dest_vms, int *dest_perms, int dest_nelems);
#define MUDI_DEVICE_NAME "mudi_audio_shared"
#define MUDI_PLATFORM_NAME "mudi-audio-shared"
#define MUDI_SHARE _IO('M', 3)
#define MUDI_UNSHARE _IO('M', 4)
#else
#define MUDI_DEVICE_NAME "mudi_audio_dma"
#define MUDI_PLATFORM_NAME "mudi-audio-dma"
#endif
struct mudi_dma_request {
	u32 version;
	s32 fd;
	u64 address;
	u64 bytes;
	u32 flags;
	u32 reserved;
};
#define MUDI_IMPORT _IOWR('M', 1, struct mudi_dma_request)
#define MUDI_RELEASE _IO('M', 2)

static struct platform_device *dma_device;
static u64 pool_start, pool_size;
struct mudi_dma_file {
	struct mutex lock;
	struct dma_buf *buffer;
	struct dma_buf_attachment *attachment;
	struct sg_table *table;
#ifdef MUDI_SHARED_BUILD
	bool shared;
#endif
};

static void release_buffer(struct mudi_dma_file *f)
{
	if (f->table)
		dma_buf_unmap_attachment(f->attachment, f->table, DMA_BIDIRECTIONAL);
	if (f->attachment)
		dma_buf_detach(f->buffer, f->attachment);
	if (f->buffer)
		dma_buf_put(f->buffer);
	f->table = NULL;
	f->attachment = NULL;
	f->buffer = NULL;
}

static int mudi_open(struct inode *inode, struct file *file)
{
	struct mudi_dma_file *f = kzalloc(sizeof(*f), GFP_KERNEL);
	if (!f)
		return -ENOMEM;
	mutex_init(&f->lock);
	file->private_data = f;
	return 0;
}

static int mudi_close(struct inode *inode, struct file *file)
{
	struct mudi_dma_file *f = file->private_data;
#ifdef MUDI_SHARED_BUILD
	if (f->shared) {
		/* An unexpected close does not prove DSP quiescence. Preserve the
		 * allocation and the explicit module reference instead of returning
		 * remote-accessible pages to the heap or revoking access mid-use.
		 */
		pr_err("mudi_audio_shared: unclosed shared buffer retained; module pinned, resource audit required\n");
		return 0;
	}
#endif
	release_buffer(f);
	kfree(f);
	return 0;
}

static long mudi_ioctl(struct file *file, unsigned int command, unsigned long arg)
{
	struct mudi_dma_file *f = file->private_data;
	struct mudi_dma_request r;
	u64 address;
	long ret = 0;
	if (command != MUDI_IMPORT && command != MUDI_RELEASE
#ifdef MUDI_SHARED_BUILD
	    && command != MUDI_SHARE && command != MUDI_UNSHARE
#endif
	   )
		return -ENOTTY;
	mutex_lock(&f->lock);
#ifdef MUDI_SHARED_BUILD
	if (command == MUDI_SHARE || command == MUDI_UNSHARE) {
		int src[2] = {3, 0}, dst[2] = {15, 3}, perms[2] = {6, 6};
		if (!f->buffer || !f->table) { ret = -ENODATA; goto out; }
		if ((command == MUDI_SHARE) == f->shared) { ret = -EALREADY; goto out; }
		address = sg_dma_address(f->table->sgl);
		if (command == MUDI_SHARE) {
			if (!try_module_get(THIS_MODULE)) { ret = -ENODEV; goto out; }
			ret = hyp_assign_phys(address, f->buffer->size, src, 1, dst, perms, 2);
			if (ret) module_put(THIS_MODULE);
			else f->shared = true;
		} else {
			src[0] = 15; src[1] = 3; dst[0] = 3; perms[0] = 7;
			ret = hyp_assign_phys(address, f->buffer->size, src, 2, dst, perms, 1);
			if (!ret) { f->shared = false; module_put(THIS_MODULE); }
		}
		pr_info("mudi_audio_shared: owned %s %llu bytes, result %ld\n",
			command == MUDI_SHARE ? "share" : "unshare", (u64)f->buffer->size, ret);
		goto out;
	}
#endif
	if (command == MUDI_RELEASE) {
#ifdef MUDI_SHARED_BUILD
		if (f->shared) { ret = -EBUSY; goto out; }
#endif
		release_buffer(f);
		goto out;
	}
	if (f->buffer) {
		ret = -EBUSY;
		goto out;
	}
	if (copy_from_user(&r, (void __user *)arg, sizeof(r))) {
		ret = -EFAULT;
		goto out;
	}
	if (r.version != MUDI_ABI || r.fd < 0 || r.address || r.bytes ||
	    r.flags || r.reserved) {
		ret = -EINVAL;
		goto out;
	}
	f->buffer = dma_buf_get(r.fd);
	if (IS_ERR(f->buffer)) {
		ret = PTR_ERR(f->buffer);
		f->buffer = NULL;
		goto out;
	}
	/* Runtime fdinfo confirms the allocator's final exporter name.
	 * The address check below also restricts import to the audio pool.
	 */
	if (!f->buffer->exp_name || strcmp(f->buffer->exp_name, "qcom,audio") ||
	    f->buffer->size < PAGE_SIZE || f->buffer->size > 65536 ||
	    f->buffer->size % PAGE_SIZE) {
		ret = -EINVAL;
		goto fail;
	}
	f->attachment = dma_buf_attach(f->buffer, &dma_device->dev);
	if (IS_ERR(f->attachment)) {
		ret = PTR_ERR(f->attachment);
		f->attachment = NULL;
		goto fail;
	}
	f->table = dma_buf_map_attachment(f->attachment, DMA_BIDIRECTIONAL);
	if (IS_ERR(f->table)) {
		ret = PTR_ERR(f->table);
		f->table = NULL;
		goto fail;
	}
	if (f->table->nents != 1 || f->table->orig_nents != 1 ||
	    sg_dma_len(f->table->sgl) != f->buffer->size) {
		ret = -ERANGE;
		goto fail;
	}
	address = sg_dma_address(f->table->sgl);
	if (address < pool_start || address - pool_start >= pool_size ||
	    f->buffer->size > pool_size - (address - pool_start) ||
	    address % PAGE_SIZE) {
		ret = -ERANGE;
		goto fail;
	}
	r.address = address;
	r.bytes = f->buffer->size;
	r.flags = MUDI_DSP_UNVERIFIED;
	if (copy_to_user((void __user *)arg, &r, sizeof(r))) {
		ret = -EFAULT;
		goto fail;
	}
	goto out;
fail:
	release_buffer(f);
out:
	mutex_unlock(&f->lock);
	return ret;
}

static const struct file_operations mudi_operations = {
	.owner = THIS_MODULE,
	.open = mudi_open,
	.release = mudi_close,
	.unlocked_ioctl = mudi_ioctl,
	.compat_ioctl = mudi_ioctl,
	.llseek = no_llseek,
};
static struct miscdevice mudi_misc = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = MUDI_DEVICE_NAME,
	.fops = &mudi_operations,
	.mode = 0600,
};

static int __init mudi_init(void)
{
	struct device_node *node;
	const __be32 *reg;
	int length, ret;
	node = of_find_node_by_path("/reserved-memory/audio_heap_region@88b00000");
	if (!node)
		return -ENODEV;
	reg = of_get_property(node, "reg", &length);
	if (!reg || length != 16) {
		of_node_put(node);
		return -EINVAL;
	}
	pool_start = of_read_number(reg, 2);
	pool_size = of_read_number(reg + 2, 2);
	of_node_put(node);
	if (pool_start != 0x88b00000 || pool_size != 0x400000)
		return -ENODEV;
#ifdef MUDI_SHARED_BUILD
	node = of_find_node_by_path("/soc/qcom,msm-audio-ion");
	if (!node) return -ENODEV;
	ret = of_device_is_compatible(node, "qcom,msm-audio-ion-cma") &&
		of_property_read_bool(node, "qcom,scm-mp-enabled");
	reg = of_get_property(node, "memory-region", &length);
	ret = ret && reg && length == 4 && be32_to_cpu(*reg) == 0x18c;
	of_node_put(node);
	if (!ret) return -ENODEV;
#endif
	dma_device = platform_device_register_simple(MUDI_PLATFORM_NAME, -1, NULL, 0);
	if (IS_ERR(dma_device))
		return PTR_ERR(dma_device);
	ret = dma_coerce_mask_and_coherent(&dma_device->dev, DMA_BIT_MASK(32));
	if (ret)
		goto remove;
	mudi_misc.parent = &dma_device->dev;
	ret = misc_register(&mudi_misc);
	if (!ret) {
		pr_info("mudi_audio_dma: owned DMA-BUF import ABI 1, DSP access unverified\n");
		return 0;
	}
remove:
	platform_device_unregister(dma_device);
	return ret;
}

static void __exit mudi_exit(void)
{
	misc_deregister(&mudi_misc);
	platform_device_unregister(dma_device);
}
module_init(mudi_init);
module_exit(mudi_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Mudi owned audio DMA-BUF import; no cellular TX or remote memory access");
MODULE_IMPORT_NS(DMA_BUF);

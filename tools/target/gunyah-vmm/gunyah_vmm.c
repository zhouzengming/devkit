// SPDX-License-Identifier: GPL-2.0-only
/*
 * Minimal board-agnostic Gunyah Secondary Linux VM Monitor (gunyah-vmm)
 *
 * Supports both Qualcomm QTVM PIL_ELF authenticated VMs (--mdt) and standard
 * unauthenticated Gunyah VMs, streaming Guest RM Console (ttyGH0) output via
 * /dev/gunyah VM fd read() and optional proxy vCPU execution.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <linux/ioctl.h>
#include <linux/types.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#define GH_IOCTL_TYPE			'G'
#define GH_ANDROID_IOCTL_TYPE		'A'

enum gh_mem_flags {
	GH_MEM_ALLOW_READ	= 1UL << 0,
	GH_MEM_ALLOW_WRITE	= 1UL << 1,
	GH_MEM_ALLOW_EXEC	= 1UL << 2,
};

struct gh_userspace_memory_region {
	__u32 label;
	__u32 flags;
	__u64 guest_phys_addr;
	__u64 memory_size;
	__u64 userspace_addr;
};

struct gh_vm_dtb_config {
	__u64 guest_phys_addr;
	__u64 size;
};

enum gh_fn_type {
	GH_FN_VCPU = 1,
	GH_FN_IRQFD,
	GH_FN_IOEVENTFD,
};

struct gh_fn_vcpu_arg {
	__u32 id;
};

struct gh_fn_desc {
	__u32 type;
	__u32 arg_size;
	__u64 arg;
};

enum gh_vm_status {
	GH_VM_STATUS_LOAD_FAILED	= 1,
	GH_VM_STATUS_EXITED		= 2,
	GH_VM_STATUS_CRASHED		= 3,
};

#define GH_VM_MAX_EXIT_REASON_SIZE	8u

struct gh_vm_exit_info {
	__u16 type;
	__u16 padding;
	__u32 reason_size;
	__u8 reason[GH_VM_MAX_EXIT_REASON_SIZE];
};

enum gh_vcpu_exit {
	GH_VCPU_EXIT_UNKNOWN,
	GH_VCPU_EXIT_MMIO,
	GH_VCPU_EXIT_STATUS,
};

struct gh_vcpu_run {
	__u8 immediate_exit;
	__u8 padding[7];
	__u32 exit_reason;
	union {
		struct {
			__u64 phys_addr;
			__u8  data[8];
			__u32 len;
			__u8  is_write;
		} mmio;
		struct {
			enum gh_vm_status status;
			struct gh_vm_exit_info exit_info;
		} status;
	};
};

struct gh_vm_qcom_auth_config {
	__u16 vmid;
	__u16 auth_mech;
	__u32 pas_id;
	__u64 image_offset;
	__u64 image_size;
};

#define GH_CREATE_VM			_IO(GH_IOCTL_TYPE, 0x0)
#define GH_VM_SET_USER_MEM_REGION	_IOW(GH_IOCTL_TYPE, 0x1, struct gh_userspace_memory_region)
#define GH_VM_SET_DTB_CONFIG		_IOW(GH_IOCTL_TYPE, 0x2, struct gh_vm_dtb_config)
#define GH_VM_START			_IO(GH_IOCTL_TYPE, 0x3)
#define GH_VM_ADD_FUNCTION		_IOW(GH_IOCTL_TYPE, 0x4, struct gh_fn_desc)
#define GH_VCPU_RUN			_IO(GH_IOCTL_TYPE, 0x5)
#define GH_VCPU_MMAP_SIZE		_IO(GH_IOCTL_TYPE, 0x6)
#define GH_VM_ANDROID_LEND_USER_MEM	_IOW(GH_ANDROID_IOCTL_TYPE, 0x11, struct gh_userspace_memory_region)
#define GH_VM_QCOM_SET_AUTH_CONFIG	_IOW(GH_ANDROID_IOCTL_TYPE, 0x13, struct gh_vm_qcom_auth_config)

#define MAX_VCPUS		8
#define DEFAULT_GUEST_BASE	0x80000000ULL
#define DEFAULT_MEM_MIB		64ULL
#define KERNEL_OFFSET		0x00000000ULL
#define INITRD_OFFSET		0x02400000ULL
#define DTB_OFFSET		0x02800000ULL
#define DTB_REGION_SIZE		0x00100000ULL
#define UART_BASE		0x000003f8ULL

#define SHM_CONSOLE_LABEL	0x14U
#define SHM_CONSOLE_GPA		0x85000000ULL
#define SHM_CONSOLE_SIZE	0x1000ULL
#define GH_SHM_CONS_MAGIC	0x4748534dU
#define GH_SHM_EXIT_MAGIC	0xdead0004U
#define GH_SHM_RING_SIZE	4032U

struct gh_shm_console {
	uint32_t magic;
	uint32_t ring_size;
	uint32_t write_pos;
	uint32_t read_pos;
	uint32_t exit_code;
	uint32_t reserved[11];
	char     ring[GH_SHM_RING_SIZE];
};

struct vcpu_ctx {
	int id;
	int fd;
	size_t mmap_sz;
	struct gh_vcpu_run *run;
	struct vcpu_ctx *all_vcpus;
	int num_vcpus;
};

struct console_ctx {
	int vm_fd;
	struct gh_shm_console *shm;
	struct vcpu_ctx *vcpus;
	int num_vcpus;
};

static pthread_mutex_t uart_lock = PTHREAD_MUTEX_INITIALIZER;
static uint8_t uart_regs[8];
static uint8_t uart_dll = 1, uart_dlm = 0;
static volatile int vm_done;
static volatile int vm_exit_code;

static void handle_uart_mmio(struct gh_vcpu_run *run)
{
	uint64_t off = run->mmio.phys_addr - UART_BASE;

	pthread_mutex_lock(&uart_lock);
	if (run->mmio.is_write) {
		uint8_t val = run->mmio.data[0];

		if (off == 0) {
			if (uart_regs[3] & 0x80) {
				uart_dll = val;
			} else {
				putchar(val);
				fflush(stdout);
			}
		} else if (off == 1 && (uart_regs[3] & 0x80)) {
			uart_dlm = val;
		} else if (off < 8) {
			uart_regs[off] = val;
		}
	} else {
		uint8_t val = 0;

		if (off == 0 && (uart_regs[3] & 0x80))
			val = uart_dll;
		else if (off == 1 && (uart_regs[3] & 0x80))
			val = uart_dlm;
		else if (off == 2)
			val = 0x01;
		else if (off == 5)
			val = 0x60;
		else if (off < 8)
			val = uart_regs[off];

		memset(run->mmio.data, 0, sizeof(run->mmio.data));
		run->mmio.data[0] = val;
	}
	pthread_mutex_unlock(&uart_lock);
}

static void signal_all_vcpus_exit(struct vcpu_ctx *vcpus, int num_vcpus)
{
	int i;

	for (i = 0; i < num_vcpus; i++) {
		if (vcpus[i].run != MAP_FAILED && vcpus[i].run)
			vcpus[i].run->immediate_exit = 1;
	}
}

static int drain_shm_console(struct gh_shm_console *shm)
{
	uint32_t wpos, rpos, avail, chunk;
	int drained = 0;

	if (!shm)
		return 0;

	wpos = __atomic_load_n(&shm->write_pos, __ATOMIC_ACQUIRE);
	rpos = __atomic_load_n(&shm->read_pos, __ATOMIC_RELAXED);
	avail = wpos - rpos;
	if (avail > GH_SHM_RING_SIZE) {
		rpos = wpos - GH_SHM_RING_SIZE;
		avail = GH_SHM_RING_SIZE;
	}
	while (avail > 0) {
		uint32_t idx = rpos % GH_SHM_RING_SIZE;

		chunk = GH_SHM_RING_SIZE - idx;
		if (chunk > avail)
			chunk = avail;
		pthread_mutex_lock(&uart_lock);
		fwrite(&shm->ring[idx], 1, chunk, stdout);
		fflush(stdout);
		pthread_mutex_unlock(&uart_lock);
		rpos += chunk;
		avail -= chunk;
		drained = 1;
	}
	if (drained)
		__atomic_store_n(&shm->read_pos, rpos, __ATOMIC_RELEASE);
	return drained;
}

static int drain_rm_console(int vm_fd, int *eof_out)
{
	char buf[512];
	int drained = 0;

	for (;;) {
		ssize_t n = read(vm_fd, buf, sizeof(buf));

		if (n > 0) {
			pthread_mutex_lock(&uart_lock);
			fwrite(buf, 1, (size_t)n, stdout);
			fflush(stdout);
			pthread_mutex_unlock(&uart_lock);
			drained = 1;
		} else if (n == 0) {
			if (eof_out)
				*eof_out = 1;
			break;
		} else {
			if (errno == EINTR)
				continue;
			break;
		}
	}
	return drained;
}

static void *console_thread_fn(void *arg)
{
	struct console_ctx *ctx = arg;
	int eof = 0;

	while (!vm_done && !eof) {
		int active = 0;

		active |= drain_rm_console(ctx->vm_fd, &eof);
		active |= drain_shm_console(ctx->shm);

		if (ctx->shm &&
		    __atomic_load_n(&ctx->shm->exit_code, __ATOMIC_ACQUIRE) == GH_SHM_EXIT_MAGIC) {
			usleep(20000);
			drain_shm_console(ctx->shm);
			drain_rm_console(ctx->vm_fd, &eof);
			vm_exit_code = 0;
			vm_done = 1;
			signal_all_vcpus_exit(ctx->vcpus, ctx->num_vcpus);
			break;
		}

		if (!active && !eof && !vm_done)
			usleep(2000);
	}

	usleep(10000);
	drain_shm_console(ctx->shm);
	drain_rm_console(ctx->vm_fd, NULL);
	return NULL;
}

static void *vcpu_thread_fn(void *arg)
{
	struct vcpu_ctx *v = arg;

	while (!vm_done) {
		int ret = ioctl(v->fd, GH_VCPU_RUN, 0);

		if (ret < 0) {
			if (errno == EINTR || errno == EAGAIN)
				continue;
			if (!vm_done) {
				fprintf(stderr, "\n[vcpu%d] GH_VCPU_RUN error: %s\n",
					v->id, strerror(errno));
				vm_exit_code = 1;
			}
			break;
		}

		if (v->run->exit_reason == GH_VCPU_EXIT_MMIO) {
			if (v->run->mmio.phys_addr >= UART_BASE &&
			    v->run->mmio.phys_addr < UART_BASE + 8) {
				handle_uart_mmio(v->run);
			} else if (!v->run->mmio.is_write) {
				memset(v->run->mmio.data, 0, sizeof(v->run->mmio.data));
			}
		} else if (v->run->exit_reason == GH_VCPU_EXIT_STATUS) {
			vm_done = 1;
			if (v->run->status.status != GH_VM_STATUS_EXITED)
				vm_exit_code = 2;
			signal_all_vcpus_exit(v->all_vcpus, v->num_vcpus);
			printf("\n[vcpu%d] VM exited: status=%u exit_type=%u\n",
			       v->id, v->run->status.status, v->run->status.exit_info.type);
			break;
		}
	}
	return NULL;
}

static ssize_t load_file(const char *path, void *dst, size_t max_sz)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC);
	struct stat st;
	size_t total = 0;

	if (fd < 0) {
		perror(path);
		return -1;
	}
	if (fstat(fd, &st) < 0 || (size_t)st.st_size > max_sz) {
		fprintf(stderr, "%s: invalid size %lld (max %zu)\n",
			path, (long long)st.st_size, max_sz);
		close(fd);
		return -1;
	}
	while (total < (size_t)st.st_size) {
		ssize_t n = read(fd, (char *)dst + total, (size_t)st.st_size - total);

		if (n <= 0) {
			perror("read");
			close(fd);
			return -1;
		}
		total += (size_t)n;
	}
	close(fd);
	return (ssize_t)total;
}

static void usage(const char *prog)
{
	fprintf(stderr,
		"Usage: %s --kernel <Image> --dtb <guest.dtb> [options]\n"
		"Options:\n"
		"  -k, --kernel <path>      ARM64 Linux Image (required)\n"
		"  -d, --dtb <path>         Compiled Guest DTB with qcom,vm-config (required)\n"
		"  -i, --initrd <path>      Optional initramfs archive (@ +0x2400000)\n"
		"  -m, --mdt <path>         Optional QCOM PIL_ELF .mdt metadata (@ top 4 KiB page)\n"
		"  -c, --cpus <N>           Number of vCPUs (1..%d, default: 2)\n"
		"  -M, --mem-mib <MiB>      Guest RAM parcel size in MiB (default: %llu)\n"
		"  -b, --guest-base <addr>  Guest base IPA (default: 0x%llx)\n"
		"  -v, --vmid <id>          Requested static VMID for PIL_ELF (default: 0x31)\n"
		"  -p, --pas-id <id>        TrustZone PAS ID for PIL_ELF (default: 0x22)\n"
		"  -P, --proxy              Use userspace proxy GH_VCPU_RUN scheduling (default)\n"
		"  -N, --native-sched       Use EL2 native hypervisor scheduling\n"
		"  -S, --share              Use MEM_SHARE instead of MEM_LEND\n"
		"      --no-shm             Disable shared-memory ring console (@ 0x85000000)\n"
		"  -h, --help               Show this help message\n",
		prog, MAX_VCPUS,
		(unsigned long long)DEFAULT_MEM_MIB,
		(unsigned long long)DEFAULT_GUEST_BASE);
}

int main(int argc, char **argv)
{
	static const struct option long_opts[] = {
		{ "kernel",       required_argument, NULL, 'k' },
		{ "dtb",          required_argument, NULL, 'd' },
		{ "initrd",       required_argument, NULL, 'i' },
		{ "mdt",          required_argument, NULL, 'm' },
		{ "cpus",         required_argument, NULL, 'c' },
		{ "mem-mib",      required_argument, NULL, 'M' },
		{ "guest-base",   required_argument, NULL, 'b' },
		{ "vmid",         required_argument, NULL, 'v' },
		{ "pas-id",       required_argument, NULL, 'p' },
		{ "proxy",        no_argument,       NULL, 'P' },
		{ "native-sched", no_argument,       NULL, 'N' },
		{ "share",        no_argument,       NULL, 'S' },
		{ "no-shm",       no_argument,       NULL, 1000 },
		{ "help",         no_argument,       NULL, 'h' },
		{ NULL, 0, NULL, 0 }
	};
	const char *img_path = NULL, *dtb_path = NULL, *initrd_path = NULL, *mdt_path = NULL;
	uint64_t guest_base = DEFAULT_GUEST_BASE;
	uint64_t mem_mib = DEFAULT_MEM_MIB;
	uint64_t guest_size, meta_offset;
	uint16_t req_vmid = 0x31;
	uint32_t req_pas = 0x22;
	int num_vcpus = 2;
	int use_proxy = 1;
	int force_share = 0;
	int use_shm = 1;
	int opt, i, fl, gh_fd = -1, vm_fd = -1, rc = 1;
	void *guest_mem = MAP_FAILED;
	void *shm_mem = MAP_FAILED;
	struct gh_userspace_memory_region mem_region = {};
	struct gh_userspace_memory_region shm_region = {};
	struct gh_vm_dtb_config dtb_cfg = {};
	struct vcpu_ctx vcpus[MAX_VCPUS] = {};
	struct console_ctx cons_ctx = {};
	pthread_t threads[MAX_VCPUS];
	pthread_t cons_thread;
	int cons_started = 0;
	ssize_t img_sz = 0, dtb_sz = 0, initrd_sz = 0, mdt_sz = 0;

	for (i = 0; i < MAX_VCPUS; i++) {
		vcpus[i].fd = -1;
		vcpus[i].run = MAP_FAILED;
	}

	while ((opt = getopt_long(argc, argv, "k:d:i:m:c:M:b:v:p:PNSh", long_opts, NULL)) != -1) {
		switch (opt) {
		case 'k':
			img_path = optarg;
			break;
		case 'd':
			dtb_path = optarg;
			break;
		case 'i':
			initrd_path = optarg;
			break;
		case 'm':
			mdt_path = optarg;
			break;
		case 'c':
			num_vcpus = (int)strtol(optarg, NULL, 0);
			break;
		case 'M':
			mem_mib = strtoull(optarg, NULL, 0);
			break;
		case 'b':
			guest_base = strtoull(optarg, NULL, 0);
			break;
		case 'v':
			req_vmid = (uint16_t)strtoul(optarg, NULL, 0);
			break;
		case 'p':
			req_pas = (uint32_t)strtoul(optarg, NULL, 0);
			break;
		case 'P':
			use_proxy = 1;
			break;
		case 'N':
			use_proxy = 0;
			break;
		case 'S':
			force_share = 1;
			break;
		case 1000:
			use_shm = 0;
			break;
		default:
			usage(argv[0]);
			return opt == 'h' ? 0 : 1;
		}
	}

	if (!img_path || !dtb_path || num_vcpus < 1 || num_vcpus > MAX_VCPUS || mem_mib < 48) {
		usage(argv[0]);
		return 1;
	}

	guest_size = mem_mib * 1024ULL * 1024ULL;
	meta_offset = guest_size - 0x1000ULL;

	setvbuf(stdout, NULL, _IONBF, 0);
	printf("[gunyah-vmm] Opening /dev/gunyah (cpus=%d, mem=%llu MiB, auth=%s)...\n",
	       num_vcpus, (unsigned long long)mem_mib,
	       mdt_path ? "QCOM_PIL_ELF" : "NONE");

	gh_fd = open("/dev/gunyah", O_RDWR | O_CLOEXEC);
	if (gh_fd < 0) {
		perror("open(/dev/gunyah)");
		goto out;
	}

	vm_fd = ioctl(gh_fd, GH_CREATE_VM, 0);
	if (vm_fd < 0) {
		perror("ioctl(GH_CREATE_VM)");
		goto out;
	}

	guest_mem = mmap(NULL, guest_size, PROT_READ | PROT_WRITE,
			 MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (guest_mem == MAP_FAILED) {
		perror("mmap(guest_mem)");
		goto out;
	}
	memset(guest_mem, 0, guest_size);

	img_sz = load_file(img_path, (char *)guest_mem + KERNEL_OFFSET,
			   INITRD_OFFSET - KERNEL_OFFSET);
	dtb_sz = load_file(dtb_path, (char *)guest_mem + DTB_OFFSET, DTB_REGION_SIZE);
	if (img_sz < 0 || dtb_sz < 0)
		goto out;

	if (initrd_path) {
		initrd_sz = load_file(initrd_path, (char *)guest_mem + INITRD_OFFSET,
				      DTB_OFFSET - INITRD_OFFSET);
		if (initrd_sz < 0)
			goto out;
	}

	if (mdt_path) {
		mdt_sz = load_file(mdt_path, (char *)guest_mem + meta_offset, 0x1000);
		if (mdt_sz < 0)
			goto out;
	}

	printf("[gunyah-vmm] Loaded Image (%zd B @ +0x%llx), initrd (%zd B @ +0x%llx), DTB (%zd B @ +0x%llx)",
	       img_sz, (unsigned long long)KERNEL_OFFSET,
	       initrd_sz, (unsigned long long)INITRD_OFFSET,
	       dtb_sz, (unsigned long long)DTB_OFFSET);
	if (mdt_path)
		printf(", MDT (%zd B @ +0x%llx)", mdt_sz, (unsigned long long)meta_offset);
	printf("\n");

	mem_region.label = 0;
	mem_region.flags = GH_MEM_ALLOW_READ | GH_MEM_ALLOW_WRITE | GH_MEM_ALLOW_EXEC;
	mem_region.guest_phys_addr = guest_base;
	mem_region.memory_size = guest_size;
	mem_region.userspace_addr = (uint64_t)(uintptr_t)guest_mem;

	if (!force_share) {
		if (ioctl(vm_fd, GH_VM_ANDROID_LEND_USER_MEM, &mem_region) < 0) {
			perror("ioctl(GH_VM_ANDROID_LEND_USER_MEM)");
			goto out;
		}
	} else {
		if (ioctl(vm_fd, GH_VM_SET_USER_MEM_REGION, &mem_region) < 0) {
			perror("ioctl(GH_VM_SET_USER_MEM_REGION)");
			goto out;
		}
	}

	if (use_shm) {
		struct gh_shm_console *shm;

		shm_mem = mmap(NULL, SHM_CONSOLE_SIZE, PROT_READ | PROT_WRITE,
			       MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
		if (shm_mem == MAP_FAILED) {
			perror("mmap(shm_mem)");
			goto out;
		}
		memset(shm_mem, 0, SHM_CONSOLE_SIZE);
		shm = shm_mem;
		shm->magic = GH_SHM_CONS_MAGIC;
		shm->ring_size = GH_SHM_RING_SIZE;
		__atomic_thread_fence(__ATOMIC_RELEASE);

		shm_region.label = SHM_CONSOLE_LABEL;
		shm_region.flags = GH_MEM_ALLOW_READ | GH_MEM_ALLOW_WRITE | GH_MEM_ALLOW_EXEC;
		shm_region.guest_phys_addr = SHM_CONSOLE_GPA;
		shm_region.memory_size = SHM_CONSOLE_SIZE;
		shm_region.userspace_addr = (uint64_t)(uintptr_t)shm_mem;
		if (ioctl(vm_fd, GH_VM_SET_USER_MEM_REGION, &shm_region) < 0) {
			perror("ioctl(GH_VM_SET_USER_MEM_REGION shm)");
			goto out;
		}
	}

	if (mdt_path) {
		struct gh_vm_qcom_auth_config auth_cfg = {
			.vmid = req_vmid,
			.auth_mech = 1, /* GH_RM_VM_AUTH_QCOM_PIL_ELF */
			.pas_id = req_pas,
			.image_offset = meta_offset,
			.image_size = (uint64_t)mdt_sz,
		};
		if (ioctl(vm_fd, GH_VM_QCOM_SET_AUTH_CONFIG, &auth_cfg) < 0) {
			perror("ioctl(GH_VM_QCOM_SET_AUTH_CONFIG)");
			goto out;
		}
	}

	if (use_proxy) {
		for (i = 0; i < num_vcpus; i++) {
			struct gh_fn_vcpu_arg vcpu_arg = { .id = (uint32_t)i };
			struct gh_fn_desc fn = {
				.type = GH_FN_VCPU,
				.arg_size = sizeof(vcpu_arg),
				.arg = (uint64_t)(uintptr_t)&vcpu_arg,
			};
			int mmap_sz;

			vcpus[i].id = i;
			vcpus[i].all_vcpus = vcpus;
			vcpus[i].num_vcpus = num_vcpus;
			vcpus[i].fd = ioctl(vm_fd, GH_VM_ADD_FUNCTION, &fn);
			if (vcpus[i].fd < 0) {
				perror("ioctl(GH_VM_ADD_FUNCTION VCPU)");
				goto out;
			}
			mmap_sz = ioctl(vcpus[i].fd, GH_VCPU_MMAP_SIZE, 0);
			if (mmap_sz < 0) {
				perror("ioctl(GH_VCPU_MMAP_SIZE)");
				goto out;
			}
			vcpus[i].mmap_sz = (size_t)mmap_sz;
			vcpus[i].run = mmap(NULL, vcpus[i].mmap_sz, PROT_READ | PROT_WRITE,
					    MAP_SHARED, vcpus[i].fd, 0);
			if (vcpus[i].run == MAP_FAILED) {
				perror("mmap(vcpu_run)");
				goto out;
			}
		}
	}

	dtb_cfg.guest_phys_addr = guest_base + DTB_OFFSET;
	dtb_cfg.size = DTB_REGION_SIZE;
	if (ioctl(vm_fd, GH_VM_SET_DTB_CONFIG, &dtb_cfg) < 0) {
		perror("ioctl(GH_VM_SET_DTB_CONFIG)");
		goto out;
	}

	printf("[gunyah-vmm] Starting %d-vCPU Gunyah Guest VM (%s scheduler)...\n",
	       num_vcpus, use_proxy ? "proxy" : "EL2 native");
	if (ioctl(vm_fd, GH_VM_START, 0) < 0) {
		perror("ioctl(GH_VM_START)");
		goto out;
	}

	fl = fcntl(vm_fd, F_GETFL, 0);
	if (fl >= 0)
		(void)fcntl(vm_fd, F_SETFL, fl | O_NONBLOCK);

	printf("[gunyah-vmm] GH_VM_START succeeded! Streaming Guest console...\n");

	cons_ctx.vm_fd = vm_fd;
	cons_ctx.shm = shm_mem != MAP_FAILED ? (struct gh_shm_console *)shm_mem : NULL;
	cons_ctx.vcpus = vcpus;
	cons_ctx.num_vcpus = num_vcpus;

	if (pthread_create(&cons_thread, NULL, console_thread_fn, &cons_ctx) == 0)
		cons_started = 1;

	if (use_proxy) {
		for (i = 0; i < num_vcpus; i++)
			pthread_create(&threads[i], NULL, vcpu_thread_fn, &vcpus[i]);

		for (i = 0; i < num_vcpus; i++)
			pthread_join(threads[i], NULL);
		vm_done = 1;
	}

	if (cons_started)
		pthread_join(cons_thread, NULL);

	rc = vm_exit_code;
	printf("\n[gunyah-vmm] Guest VM session finished (rc=%d).\n", rc);

out:
	for (i = 0; i < num_vcpus; i++) {
		if (vcpus[i].run != MAP_FAILED)
			munmap(vcpus[i].run, vcpus[i].mmap_sz);
		if (vcpus[i].fd >= 0)
			close(vcpus[i].fd);
	}
	if (vm_fd >= 0)
		close(vm_fd);
	if (gh_fd >= 0)
		close(gh_fd);
	if (shm_mem != MAP_FAILED)
		munmap(shm_mem, SHM_CONSOLE_SIZE);
	if (guest_mem != MAP_FAILED)
		munmap(guest_mem, guest_size);
	return rc;
}

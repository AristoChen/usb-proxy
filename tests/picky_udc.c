/*
 * Preloaded into usb-proxy, this makes dummy_hcd refuse what other UDCs do:
 *
 * - While the bus is suspended, dwc2 fails every endpoint transfer with EAGAIN.
 * - When the host clears a halt, dwc3 gives the endpoint's transfer back with
 *   EPIPE, or ECONNRESET before Linux 5.13, and dwc2 with EINPROGRESS.
 *   usb-proxy doesn't see that request, so here it happens to the first
 *   transfers of each thread.
 *
 * With LATE_TRANSFERS set, it refuses nothing, but each transfer waits until its
 * thread gets a signal. usb-proxy stops the thread with one, which comes too
 * early then to interrupt the transfer.
 *
 * With FULL_SPEED=refuse, the gadget can't run below high speed, as with musb.
 * With FULL_SPEED=ignore, it runs at high speed all the same, as with ChipIdea.
 */
#include <errno.h>
#include <linux/usb/raw_gadget.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>

static const int given_back[] = { EPIPE, ECONNRESET, EINPROGRESS };
static volatile int suspended;
static __thread int transfers;

static int refuse(int error)
{
	dprintf(STDERR_FILENO, "picky_udc: %s\n", strerror(error));
	errno = error;
	return -1;
}

int ioctl(int fd, unsigned long request, ...)
{
	va_list ap;
	void *arg;
	int rv;

	va_start(ap, request);
	arg = va_arg(ap, void *);
	va_end(ap);

	const char *full_speed = getenv("FULL_SPEED");
	if (full_speed && request == USB_RAW_IOCTL_INIT) {
		struct usb_raw_init *init = arg;

		if (init->speed < USB_SPEED_HIGH) {
			// No UDC has this name, so USB_RAW_IOCTL_RUN will fail.
			if (!strcmp(full_speed, "refuse"))
				strcpy((char *)init->device_name, "none");
			else
				init->speed = USB_SPEED_HIGH;
		}
	}

	if (request == USB_RAW_IOCTL_EP_READ || request == USB_RAW_IOCTL_EP_WRITE) {
		if (getenv("LATE_TRANSFERS"))
			pause();
		else if (suspended)
			return refuse(EAGAIN);
		else if (transfers < 3)
			return refuse(given_back[transfers++]);
	}

	rv = syscall(SYS_ioctl, fd, request, arg);

	if (request == USB_RAW_IOCTL_EVENT_FETCH && rv >= 0)
		suspended = ((struct usb_raw_event *)arg)->type == USB_RAW_EVENT_SUSPEND;
	return rv;
}

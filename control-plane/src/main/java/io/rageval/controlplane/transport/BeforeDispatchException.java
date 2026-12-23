package io.rageval.controlplane.transport;

import java.io.IOException;

/** The TCP connection failed before the first HTTP request byte could be written. */
public final class BeforeDispatchException extends IOException {
    BeforeDispatchException(IOException cause) {
        super("TCP connect failed", cause);
    }
}

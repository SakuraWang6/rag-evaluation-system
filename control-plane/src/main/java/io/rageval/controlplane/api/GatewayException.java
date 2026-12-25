package io.rageval.controlplane.api;

import java.time.Duration;

public final class GatewayException extends RuntimeException {
    private final int status;
    private final boolean retryable;
    private final boolean indeterminate;
    private final Duration retryAfter;

    public GatewayException(int status, String code) {
        this(status, code, false, false, null);
    }

    public GatewayException(int status, String code, boolean retryable, boolean indeterminate, Duration retryAfter) {
        super(code);
        this.status = status;
        this.retryable = retryable;
        this.indeterminate = indeterminate;
        this.retryAfter = retryAfter;
    }

    public int status() {
        return status;
    }

    public String code() {
        return getMessage();
    }

    public boolean retryable() {
        return retryable;
    }

    public boolean indeterminate() {
        return indeterminate;
    }

    public Duration retryAfter() {
        return retryAfter;
    }
}

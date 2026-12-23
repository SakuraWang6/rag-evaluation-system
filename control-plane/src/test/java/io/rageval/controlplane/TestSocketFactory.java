package io.rageval.controlplane;

import java.io.IOException;
import java.net.ConnectException;
import java.net.InetAddress;
import java.net.Socket;
import java.net.SocketAddress;
import java.net.SocketTimeoutException;
import java.util.concurrent.atomic.AtomicInteger;
import javax.net.SocketFactory;

/** Inject faults at TCP connect, leaving real OkHttp request and retry handling in the test. */
final class TestSocketFactory extends SocketFactory {
    final AtomicInteger connects = new AtomicInteger();
    volatile int failures;
    volatile boolean refused;
    volatile Thread caller;

    void reset() {
        connects.set(0);
        failures = 0;
        refused = false;
        caller = null;
    }

    @Override
    public Socket createSocket() {
        return new Socket() {
            @Override
            public void connect(SocketAddress address, int timeout) throws IOException {
                caller = Thread.currentThread();
                if (connects.incrementAndGet() <= failures) {
                    if (refused) {
                        throw new ConnectException("Connection refused");
                    }
                    throw new SocketTimeoutException("Connect timed out");
                }
                super.connect(address, timeout);
            }
        };
    }

    @Override
    public Socket createSocket(String host, int port) throws IOException {
        return new Socket(host, port);
    }

    @Override
    public Socket createSocket(String host, int port, InetAddress local, int localPort) throws IOException {
        return new Socket(host, port, local, localPort);
    }

    @Override
    public Socket createSocket(InetAddress host, int port) throws IOException {
        return new Socket(host, port);
    }

    @Override
    public Socket createSocket(InetAddress host, int port, InetAddress local, int localPort) throws IOException {
        return new Socket(host, port, local, localPort);
    }
}

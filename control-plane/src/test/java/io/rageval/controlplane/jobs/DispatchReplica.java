package io.rageval.controlplane.jobs;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.net.URI;
import org.springframework.context.ApplicationContext;

/** Independent JVM-local dispatcher state, with the same PostgreSQL and a loopback engine. */
public final class DispatchReplica implements AutoCloseable {
    private final JobDispatcher dispatcher;

    public DispatchReplica(ApplicationContext context, URI endpoint) {
        var engine = new PythonClient(endpoint, context.getBean(ObjectMapper.class), context.getBean(ServiceTokens.class));
        var stops = new TerminalStops(context.getBean(JobStore.class), engine);
        dispatcher = new JobDispatcher(context.getBean(JobService.class), engine, stops, 1);
    }

    public void tick() {
        dispatcher.tick();
    }

    @Override
    public void close() {
        dispatcher.shutdown();
    }
}

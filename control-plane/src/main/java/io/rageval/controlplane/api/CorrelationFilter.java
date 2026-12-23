package io.rageval.controlplane.api;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.UUID;
import java.util.regex.Pattern;
import org.slf4j.MDC;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;

@Component
@Order(Ordered.HIGHEST_PRECEDENCE)
public class CorrelationFilter extends OncePerRequestFilter {
    private static final Pattern TRACE_ID = Pattern.compile("(?:tr_[a-fA-F0-9]{4,64}|[a-fA-F0-9]{32})");

    public static String currentTrace() {
        return normalize(MDC.get("trace_id"));
    }

    private static String normalize(String trace) {
        return trace != null && TRACE_ID.matcher(trace).matches()
                ? trace : "tr_" + UUID.randomUUID().toString().replace("-", "");
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        String trace = normalize(request.getHeader("X-Trace-Id"));
        response.setHeader("X-Trace-Id", trace);
        response.setHeader("Cache-Control", "no-store");
        response.setHeader("X-Call-Id", UUID.randomUUID().toString());
        try (var ignored = MDC.putCloseable("trace_id", trace)) {
            chain.doFilter(request, response);
        }
    }
}

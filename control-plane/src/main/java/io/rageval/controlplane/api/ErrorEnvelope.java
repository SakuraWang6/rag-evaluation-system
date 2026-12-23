package io.rageval.controlplane.api;

import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.annotation.JsonNaming;
import jakarta.servlet.http.HttpServletResponse;
import java.util.Locale;
import org.springframework.dao.DataAccessException;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.transaction.TransactionException;
import org.springframework.web.HttpRequestMethodNotSupportedException;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;

@JsonNaming(PropertyNamingStrategies.SnakeCaseStrategy.class)
record ErrorEnvelope(String code, String message, boolean retryable, boolean indeterminate,
                     String callId, String traceId) {
}

@RestControllerAdvice
class GatewayErrors {
    @ExceptionHandler(GatewayException.class)
    ResponseEntity<ErrorEnvelope> error(GatewayException error, HttpServletResponse response) {
        var builder = ResponseEntity.status(error.status()).contentType(MediaType.APPLICATION_JSON);
        if (error.status() == 429 || error.retryAfter() != null && error.retryAfter().isPositive()) {
            var delay = error.retryAfter();
            long seconds = delay == null ? 1 : delay.toSeconds() + (delay.getNano() > 0 ? 1 : 0);
            builder.header("Retry-After", Long.toString(Math.max(1, seconds)));
        }
        String message = error.indeterminate()
                ? "Execution could not be confirmed. Do not replay this call."
                : error.code().replace('_', ' ').toLowerCase(Locale.ROOT);
        return builder.body(new ErrorEnvelope(error.code(), message, error.retryable(), error.indeterminate(),
                response.getHeader("X-Call-Id"), response.getHeader("X-Trace-Id")));
    }

    @ExceptionHandler({DataAccessException.class, TransactionException.class})
    ResponseEntity<ErrorEnvelope> unavailable(HttpServletResponse response) {
        return error(new GatewayException(503, "POLICY_STORE_UNAVAILABLE"), response);
    }

    @ExceptionHandler(HttpRequestMethodNotSupportedException.class)
    ResponseEntity<ErrorEnvelope> unsupported(HttpRequestMethodNotSupportedException failure,
                                               HttpServletResponse response) {
        var methods = failure.getSupportedMethods();
        if (methods != null) {
            response.setHeader("Allow", String.join(", ", methods));
        }
        return error(new GatewayException(405, "METHOD_NOT_ALLOWED"), response);
    }

    @ExceptionHandler(Exception.class)
    ResponseEntity<ErrorEnvelope> unexpected(HttpServletResponse response) {
        return error(new GatewayException(500, "GATEWAY_ERROR"), response);
    }
}

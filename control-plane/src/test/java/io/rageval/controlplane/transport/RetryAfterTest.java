package io.rageval.controlplane.transport;

import static org.assertj.core.api.Assertions.assertThat;

import java.time.Duration;
import java.time.ZoneOffset;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.util.List;
import org.junit.jupiter.api.Test;

class RetryAfterTest {
    @Test
    void honorsTheLongestValidDelayIncludingHttpDate() {
        var date = ZonedDateTime.now(ZoneOffset.UTC).plusSeconds(120).format(DateTimeFormatter.RFC_1123_DATE_TIME);
        assertThat(UpstreamClient.retryAfter(List.of("5", date, "invalid")))
                .isBetween(Duration.ofSeconds(115), Duration.ofSeconds(120));
    }

    @Test
    void largeDelayCannotWrapToAnImmediateRetry() {
        assertThat(UpstreamClient.retryAfter(List.of("9999999999999999999999999999")))
                .isGreaterThan(Duration.ofDays(1));
    }
}

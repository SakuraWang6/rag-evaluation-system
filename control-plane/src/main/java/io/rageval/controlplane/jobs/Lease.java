package io.rageval.controlplane.jobs;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.UUID;

public record Lease(UUID jobId, String planDigest, long leaseEpoch, ObjectNode payload, String traceId) {}

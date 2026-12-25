package io.rageval.controlplane.api;

import static java.nio.charset.StandardCharsets.UTF_8;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;

public final class RequestDigest {
    private RequestDigest() {}

    public static String sha256(String prefix, byte[] body) {
        try {
            var sha = MessageDigest.getInstance("SHA-256");
            sha.update((prefix + "\n").getBytes(UTF_8));
            return "sha256:" + HexFormat.of().formatHex(sha.digest(body));
        } catch (NoSuchAlgorithmException impossible) {
            throw new IllegalStateException(impossible);
        }
    }
}

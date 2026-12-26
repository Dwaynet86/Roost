// Protocol v2 cryptography. Only needs mbedTLS, so it can be tested on a PC.
#pragma once
#include <mbedtls/ecdh.h>
#include <mbedtls/gcm.h>
#include <mbedtls/md.h>
#include <mbedtls/pk.h>
#include <string.h>

typedef int (*RoostRng)(void *, unsigned char *, size_t);

inline bool roostHmac(const uint8_t key[32], const uint8_t *data, size_t len, uint8_t out[32]) {
  return mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), key, 32, data, len, out) == 0;
}

// ECDH on P-256. Writes our 65-byte public key and the key K = SHA256(shared || "roost-v2" || id).
inline bool roostKeyExchange(const uint8_t peer[65], const char *id, uint8_t ours[65],
                             uint8_t key[32], RoostRng rng) {
  mbedtls_ecp_group grp;
  mbedtls_mpi d, z;
  mbedtls_ecp_point q, qp;
  mbedtls_ecp_group_init(&grp);
  mbedtls_mpi_init(&d);
  mbedtls_mpi_init(&z);
  mbedtls_ecp_point_init(&q);
  mbedtls_ecp_point_init(&qp);

  uint8_t material[32 + 8 + 32];
  size_t idLen = strlen(id), outLen = 0;
  bool ok = idLen <= 32 &&
            mbedtls_ecp_group_load(&grp, MBEDTLS_ECP_DP_SECP256R1) == 0 &&
            mbedtls_ecp_point_read_binary(&grp, &qp, peer, 65) == 0 &&
            mbedtls_ecp_check_pubkey(&grp, &qp) == 0 &&
            mbedtls_ecdh_gen_public(&grp, &d, &q, rng, nullptr) == 0 &&
            mbedtls_ecdh_compute_shared(&grp, &z, &qp, &d, rng, nullptr) == 0 &&
            mbedtls_mpi_write_binary(&z, material, 32) == 0 &&
            mbedtls_ecp_point_write_binary(&grp, &q, MBEDTLS_ECP_PF_UNCOMPRESSED, &outLen, ours, 65) == 0;
  if (ok) {
    memcpy(material + 32, "roost-v2", 8);
    memcpy(material + 40, id, idLen);
    ok = mbedtls_md(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), material, 40 + idLen, key) == 0;
  }

  mbedtls_ecp_point_free(&qp);
  mbedtls_ecp_point_free(&q);
  mbedtls_mpi_free(&z);
  mbedtls_mpi_free(&d);
  mbedtls_ecp_group_free(&grp);
  return ok;
}

// Checks an ECDSA signature over a SHA-256 hash against a PEM public key.
inline bool roostVerify(const char *pem, const uint8_t hash[32], const uint8_t *sig, size_t sigLen) {
  mbedtls_pk_context pk;
  mbedtls_pk_init(&pk);
  bool ok = mbedtls_pk_parse_public_key(&pk, (const unsigned char *)pem, strlen(pem) + 1) == 0 &&
            mbedtls_pk_verify(&pk, MBEDTLS_MD_SHA256, hash, 32, sig, sigLen) == 0;
  mbedtls_pk_free(&pk);
  return ok;
}

// AES-256-GCM decrypt. packet = 12-byte IV, ciphertext, 16-byte tag. Returns the
// plaintext length, or -1 if it was tampered with or doesn't fit.
inline int roostOpen(const uint8_t key[32], const uint8_t *packet, size_t len, const char *aad,
                     uint8_t *out, size_t max) {
  if (len < 28 || len - 28 > max) return -1;
  size_t n = len - 28;
  mbedtls_gcm_context gcm;
  mbedtls_gcm_init(&gcm);
  bool ok = mbedtls_gcm_setkey(&gcm, MBEDTLS_CIPHER_ID_AES, key, 256) == 0 &&
            mbedtls_gcm_auth_decrypt(&gcm, n, packet, 12, (const uint8_t *)aad, strlen(aad),
                                     packet + 12 + n, 16, packet + 12, out) == 0;
  mbedtls_gcm_free(&gcm);
  return ok ? (int)n : -1;
}

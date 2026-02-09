#!/usr/bin/env python3
"""
Bridge SPL token S from Solana -> Base through Wormhole Token Bridge.

IMPORTANT:
1) This script is intended for Wormhole mainnet and requires real private keys.
2) Run with a very small amount first.
3) Verify all bridge addresses in `BridgeConfig` against the official Wormhole docs
   before sending production funds.

Flow:
- Create Solana transfer transaction via Wormhole Token Bridge (lock SPL on Solana)
- Wait for VAA from guardians
- Submit VAA to Base Token Bridge `completeTransfer`
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import time
from dataclasses import dataclass
from typing import Optional
from urllib.request import Request, urlopen

from base58 import b58decode
from eth_account import Account
from eth_account.signers.local import LocalAccount
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction
from solana.rpc.api import Client as SolanaClient
from solana.rpc.commitment import Confirmed
from solana.rpc.types import TxOpts
from spl.token.constants import TOKEN_PROGRAM_ID
from spl.token.instructions import approve_checked, get_associated_token_address
from web3 import Web3


TOKEN_BRIDGE_COMPLETE_TRANSFER_ABI = [
    {
        "inputs": [{"internalType": "bytes", "name": "encodedVm", "type": "bytes"}],
        "name": "completeTransfer",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    }
]


@dataclass
class BridgeConfig:
    # Wormhole chain IDs
    solana_chain_id: int = 1
    base_chain_id: int = 30

    # Token addresses from user
    solana_token_mint: str = "3Ws5Z9ZVWZFBFPQtmUqSbL1pg1LG4jpfpMHGkUWK6UGJ"
    base_token_address: str = "0x667d0fb35364b0711b8566bee4dc3d0f96d6a688"

    # Wormhole Solana programs (mainnet)
    solana_token_bridge_program: str = "wormDTUJ6AWPNvk59vGQbDvGJmqbDTdgWgAqcLBCgUb"
    solana_core_bridge_program: str = "worm2ZoG2kUd4vFXhvjh93UUH596ayRfgQ2MgjNMTth"

    # Wormhole Base token bridge contract (VERIFY before usage)
    # If this is outdated in future, set WORMHOLE_BASE_TOKEN_BRIDGE env var.
    base_token_bridge_contract: str = os.getenv(
        "WORMHOLE_BASE_TOKEN_BRIDGE",
        "0x8D2de8f5bbd4fC17D6E6dB6C5D54A8f5b6F4f9A6",
    )

    # RPC endpoints
    solana_rpc: str = os.getenv("SOLANA_RPC", "https://api.mainnet-beta.solana.com")
    base_rpc: str = os.getenv("BASE_RPC", "https://mainnet.base.org")

    # Guardian API for signed VAAs
    wormhole_api: str = os.getenv("WORMHOLE_API", "https://api.wormholescan.io")


def http_get_json(url: str) -> dict:
    req = Request(url, headers={"accept": "application/json"})
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_get_bytes(url: str) -> bytes:
    req = Request(url, headers={"accept": "application/json"})
    with urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    vaa_b64 = body.get("vaa")
    if not vaa_b64:
        raise RuntimeError(f"No VAA in response: {body}")
    return base64.b64decode(vaa_b64)


def sol_private_key_from_base58(secret: str) -> Keypair:
    return Keypair.from_bytes(b58decode(secret))


def normalize_evm_address_to_bytes32(addr: str) -> bytes:
    raw = bytes.fromhex(addr.lower().replace("0x", ""))
    if len(raw) != 20:
        raise ValueError("Invalid EVM address")
    return b"\x00" * 12 + raw


def derive_wormhole_accounts(config: BridgeConfig, mint: Pubkey) -> dict[str, Pubkey]:
    token_bridge = Pubkey.from_string(config.solana_token_bridge_program)
    core_bridge = Pubkey.from_string(config.solana_core_bridge_program)

    config_key = Pubkey.find_program_address([b"config"], token_bridge)[0]
    custody_key = Pubkey.find_program_address([b"custody", bytes(mint)], token_bridge)[0]
    authority_signer = Pubkey.find_program_address([b"authority_signer"], token_bridge)[0]
    custody_signer = Pubkey.find_program_address([b"custody_signer"], token_bridge)[0]

    bridge_key = Pubkey.find_program_address([b"Bridge"], core_bridge)[0]
    fee_collector = Pubkey.find_program_address([b"fee_collector"], core_bridge)[0]
    emitter = Pubkey.find_program_address([b"emitter"], token_bridge)[0]
    sequence = Pubkey.find_program_address([b"Sequence", bytes(emitter)], core_bridge)[0]

    return {
        "token_bridge": token_bridge,
        "core_bridge": core_bridge,
        "config": config_key,
        "custody": custody_key,
        "authority_signer": authority_signer,
        "custody_signer": custody_signer,
        "bridge": bridge_key,
        "fee_collector": fee_collector,
        "emitter": emitter,
        "sequence": sequence,
    }


def build_transfer_native_ix(
    *,
    config: BridgeConfig,
    payer: Pubkey,
    from_token_account: Pubkey,
    mint: Pubkey,
    message: Pubkey,
    amount: int,
    recipient_chain_id: int,
    recipient_address_32: bytes,
    relayer_fee: int,
) -> Instruction:
    accts = derive_wormhole_accounts(config, mint)

    # Wormhole Token Bridge `TransferNative` instruction payload.
    # discriminator=5, amount u64, target_address [32], target_chain u16, fee u64
    data = (
        bytes([5])
        + amount.to_bytes(8, "little")
        + recipient_address_32
        + recipient_chain_id.to_bytes(2, "little")
        + relayer_fee.to_bytes(8, "little")
    )

    keys = [
        AccountMeta(pubkey=payer, is_signer=True, is_writable=True),
        AccountMeta(pubkey=accts["config"], is_signer=False, is_writable=False),
        AccountMeta(pubkey=from_token_account, is_signer=False, is_writable=True),
        AccountMeta(pubkey=mint, is_signer=False, is_writable=False),
        AccountMeta(pubkey=accts["custody"], is_signer=False, is_writable=True),
        AccountMeta(pubkey=accts["authority_signer"], is_signer=False, is_writable=False),
        AccountMeta(pubkey=accts["custody_signer"], is_signer=False, is_writable=False),
        AccountMeta(pubkey=accts["bridge"], is_signer=False, is_writable=True),
        AccountMeta(pubkey=message, is_signer=True, is_writable=True),
        AccountMeta(pubkey=accts["emitter"], is_signer=False, is_writable=False),
        AccountMeta(pubkey=accts["sequence"], is_signer=False, is_writable=True),
        AccountMeta(pubkey=accts["fee_collector"], is_signer=False, is_writable=True),
        AccountMeta(pubkey=Pubkey.from_string("SysvarC1ock11111111111111111111111111111111"), is_signer=False, is_writable=False),
        AccountMeta(pubkey=Pubkey.from_string("SysvarRent111111111111111111111111111111111"), is_signer=False, is_writable=False),
        AccountMeta(pubkey=Pubkey.from_string("11111111111111111111111111111111"), is_signer=False, is_writable=False),
        AccountMeta(pubkey=TOKEN_PROGRAM_ID, is_signer=False, is_writable=False),
        AccountMeta(pubkey=accts["core_bridge"], is_signer=False, is_writable=False),
    ]

    return Instruction(program_id=accts["token_bridge"], data=data, accounts=keys)


def wait_for_signed_vaa(
    config: BridgeConfig,
    sequence: int,
    timeout_sec: int = 300,
    poll_sec: int = 5,
) -> bytes:
    emitter = derive_wormhole_accounts(config, Pubkey.from_string(config.solana_token_mint))["emitter"]
    emitter_hex = bytes(emitter).hex()
    deadline = time.time() + timeout_sec

    while time.time() < deadline:
        url = (
            f"{config.wormhole_api}/v1/signed_vaa/"
            f"{config.solana_chain_id}/{emitter_hex}/{sequence}"
        )
        try:
            return http_get_bytes(url)
        except Exception:
            time.sleep(poll_sec)
    raise TimeoutError("Signed VAA was not available in time")


def fetch_sequence_from_tx(config: BridgeConfig, signature: str) -> int:
    url = f"{config.wormhole_api}/v1/transactions/{signature}"
    data = http_get_json(url)
    # worms scan shape can vary. We try common layouts.
    if isinstance(data, dict):
        if "sequence" in data:
            return int(data["sequence"])
        if "data" in data and isinstance(data["data"], dict) and "sequence" in data["data"]:
            return int(data["data"]["sequence"])
    raise RuntimeError(f"Cannot parse sequence from wormholescan response: {data}")


def submit_vaa_on_base(config: BridgeConfig, base_private_key: str, vaa: bytes) -> str:
    w3 = Web3(Web3.HTTPProvider(config.base_rpc))
    if not w3.is_connected():
        raise RuntimeError("Cannot connect to Base RPC")

    account: LocalAccount = Account.from_key(base_private_key)
    bridge = w3.eth.contract(
        address=Web3.to_checksum_address(config.base_token_bridge_contract),
        abi=TOKEN_BRIDGE_COMPLETE_TRANSFER_ABI,
    )

    tx = bridge.functions.completeTransfer(vaa).build_transaction(
        {
            "from": account.address,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gas": 700000,
            "maxFeePerGas": w3.eth.gas_price * 2,
            "maxPriorityFeePerGas": w3.eth.gas_price,
            "chainId": 8453,
        }
    )
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
    if receipt.status != 1:
        raise RuntimeError(f"Base redeem tx reverted: {receipt}")
    return tx_hash.hex()


def main() -> None:
    parser = argparse.ArgumentParser(description="Bridge S token from Solana to Base via Wormhole")
    parser.add_argument("--amount", type=int, required=True, help="Amount in smallest units")
    parser.add_argument("--solana-secret-base58", required=True, help="Solana keypair bytes encoded as base58")
    parser.add_argument("--base-private-key", required=True, help="Base/EVM private key (0x...)")
    parser.add_argument("--recipient-base", required=True, help="Recipient Base wallet (0x...)")
    parser.add_argument("--relayer-fee", type=int, default=0, help="Relayer fee in token units")
    args = parser.parse_args()

    config = BridgeConfig()

    sol_client = SolanaClient(config.solana_rpc, commitment=Confirmed)
    sol_payer = sol_private_key_from_base58(args.solana_secret_base58)
    mint = Pubkey.from_string(config.solana_token_mint)
    owner = sol_payer.pubkey()
    source_ata = get_associated_token_address(owner, mint)

    message = Keypair()
    recipient_32 = normalize_evm_address_to_bytes32(args.recipient_base)

    approve_ix = approve_checked(
        amount=args.amount,
        decimals=9,
        owner=owner,
        source=source_ata,
        mint=mint,
        delegate=derive_wormhole_accounts(config, mint)["authority_signer"],
        program_id=TOKEN_PROGRAM_ID,
    )

    transfer_ix = build_transfer_native_ix(
        config=config,
        payer=owner,
        from_token_account=source_ata,
        mint=mint,
        message=message.pubkey(),
        amount=args.amount,
        recipient_chain_id=config.base_chain_id,
        recipient_address_32=recipient_32,
        relayer_fee=args.relayer_fee,
    )

    recent_blockhash = Hash.from_string(sol_client.get_latest_blockhash().value.blockhash)
    msg = MessageV0.try_compile(
        payer=owner,
        instructions=[approve_ix, transfer_ix],
        address_lookup_table_accounts=[],
        recent_blockhash=recent_blockhash,
    )
    tx = VersionedTransaction(msg, [sol_payer, message])

    sig = sol_client.send_transaction(tx, opts=TxOpts(skip_preflight=False, preflight_commitment=Confirmed)).value
    print(f"Solana bridge tx: {sig}")

    sequence = fetch_sequence_from_tx(config, str(sig))
    print(f"Wormhole sequence: {sequence}")

    vaa = wait_for_signed_vaa(config, sequence)
    print(f"VAA bytes: {len(vaa)}")

    base_redeem_tx = submit_vaa_on_base(config, args.base_private_key, vaa)
    print(f"Base redeem tx: {base_redeem_tx}")


if __name__ == "__main__":
    main()

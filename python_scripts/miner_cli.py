#!/usr/bin/env python3
"""
ChipForge Miner CLI Tool
Command-line interface for miners to check status, view submissions, download challenges, and submit solutions
"""

import os
import sys
import json
import argparse
import requests
import hashlib
import secrets
import time
import zipfile
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Dict, List
import logging
import bittensor as bt
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# The challenge server rejects anything above MAX_FILE_SIZE_MB (50 MB); check before uploading.
MAX_FILE_SIZE_MB = int(os.getenv("MAX_SUBMISSION_SIZE_MB", "50"))
MAX_FILE_SIZE = MAX_FILE_SIZE_MB * 1024 * 1024


# Submission fee (when the subnet charges one). The CLI never pays more than this for one submission,
# whatever the server asks for.
MAX_FEE_TAO = float(os.getenv("MAX_SUBMISSION_FEE_TAO", "1"))
# Payments made from this machine are remembered here, so a payment whose upload failed is used by the
# next submit and never paid twice.
FEE_STORE = Path(os.getenv("CHIPFORGE_HOME", "~/.chipforge")).expanduser() / "fee_payments.json"
# The fee goes to nobody: you burn it yourself. One call on chain (add_stake_burn) buys the subnet's alpha with
# the fee and burns it, and the server only checks that you did. The server says on which network and for
# which subnet. The CLI does not take its word for it: without --network it burns only on mainnet and only for
# the ChipForge mainnet server, and on mainnet only for ChipForge's subnet unless you name another (--netuid).
MAINNET_API_URL = "https://api.chipforge.io"
MAINNET_NETUID = 108
NETWORK_NAMES = {"finney": "finney", "mainnet": "finney", "main": "finney", "test": "test", "testnet": "test"}
# Refusals after which the same payment will never be accepted (so it is not offered again)
FEE_FINAL_REFUSALS = ("already_used", "wrong_sender", "underpaid", "too_old", "no_burn")


class FeePayments:
    """The submission-fee payments made from this machine: {reference: {...}} in a small JSON file."""

    def __init__(self, path: Path = None):
        self.path = Path(path) if path else FEE_STORE

    def _load(self) -> Dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: Dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def add(self, reference: str, network: str, hotkey: str, netuid: int, amount_tao: str) -> None:
        data = self._load()
        data[f"{network}:{reference}"] = {
            "reference": reference, "network": network, "hotkey": hotkey, "netuid": int(netuid),
            "amount_tao": str(amount_tao), "paid_at": datetime.now(timezone.utc).isoformat(), "status": "unused"}
        self._save(data)

    def mark(self, reference: str, network: str, status: str, note: str = "") -> None:
        data = self._load()
        row = data.get(f"{network}:{reference}")
        if row is not None:
            row["status"], row["note"] = status, note
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._save(data)

    def unused(self, network: str, hotkey: str, netuid: int, amount_rao: int, max_age_hours: float) -> List[Dict]:
        """Burns not used yet that the server would still accept: same network, hotkey and subnet,
        at least the fee, young enough. Oldest first."""
        out = []
        for row in self._load().values():
            try:
                age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(row["paid_at"])).total_seconds() / 3600
                paid_rao = round(float(row["amount_tao"]) * 1e9)
            except (KeyError, TypeError, ValueError):
                continue
            if (row.get("status") == "unused" and row.get("network") == network and row.get("hotkey") == hotkey
                    and row.get("netuid") == int(netuid) and paid_rao >= int(amount_rao) and age_h < float(max_age_hours)):
                out.append(row)
        return sorted(out, key=lambda r: r["paid_at"])

    def all(self) -> List[Dict]:
        return sorted(self._load().values(), key=lambda r: r.get("paid_at", ""))

class FeePaymentError(Exception):
    """The fee could not be paid, or was paid but its reference could not be read (the message says which)."""


def pay_submission_fee(wallet, fee: Dict, chain_endpoint: Optional[str] = None, network: Optional[str] = None,
                       netuid: Optional[int] = None) -> str:
    """Burn the submission fee: one call (add_stake_burn) from the wallet's coldkey buys the subnet's alpha
    with the fee and burns it in the same step; nobody receives anything. Waits until the block is finalized.
    Returns the payment reference "<block number>-<extrinsic index>".
    network, netuid: what the caller checked (settle_fee); the server's word alone is not used."""
    amount = bt.Balance.from_rao(int(fee["amount_rao"]))
    subnet = int(netuid if netuid is not None else fee["netuid"])
    subtensor = bt.Subtensor(network=chain_endpoint or network or fee.get("network") or "finney")
    try:
        if not hasattr(subtensor, "add_stake_burn"):
            raise FeePaymentError("This bittensor version can't burn the fee (no add_stake_burn). Nothing was paid: "
                                  "update it with `pip install -r requirements-lock.txt` and try again.")
        response = subtensor.add_stake_burn(wallet=wallet, netuid=subnet, hotkey_ss58=wallet.hotkey.ss58_address,
                                            amount=amount, wait_for_inclusion=True, wait_for_finalization=True)
        if not response.success:
            raise FeePaymentError(f"The fee was not burned, nothing was paid: {response.message}")
        receipt = response.extrinsic_receipt
        try:
            return receipt.get_extrinsic_identifier()
        except Exception as e:
            raise FeePaymentError(
                f"The fee WAS burned (block hash {getattr(receipt, 'block_hash', '?')}, extrinsic hash "
                f"{getattr(receipt, 'extrinsic_hash', '?')}) but its reference could not be read ({e}). Do not pay "
                f"again: look the call up in an explorer and submit with --payment <block>-<extrinsic index>.")
    finally:
        try:
            subtensor.close()
        except Exception:
            pass


class SolutionSubmitter:
    """Handles solution submission to ChipForge challenge server"""
    
    def __init__(self, config):
        self.config = config
        self.wallet = bt.Wallet(config=config)
        self.api_url = config.api_url
        
        # Load private key for signatures
        self.miner_hotkey = self.wallet.hotkey.ss58_address
        # Why the last generate-submission-id / submit call was refused: {status, code, message, retry_after}
        self.last_error: Dict = {}
        self.last_result: Dict = {}       # the server's answer to the last accepted submission
        
        logger.info(f"Solution Submitter initialized")
        logger.info(f"Miner hotkey: {self.miner_hotkey}")
        logger.info(f"Challenge API URL: {self.api_url}")
    
    def create_signature(self, message: str) -> str:
        """Create signature for message using bittensor wallet (native method)"""
        try:
            # Use bittensor's native signing method - sign the raw message, not a hash
            signature_bytes = self.wallet.hotkey.sign(data=message)
            signature_hex = signature_bytes.hex()
            
            logger.debug(f"Signing with bittensor wallet (native method):")
            logger.debug(f"  Message: {message}")
            logger.debug(f"  Message length: {len(message)}")
            logger.debug(f"  Signature: {signature_hex}")
            
            return signature_hex
            
        except Exception as e:
            logger.error(f"Error creating signature: {e}")
            raise
    
    def auth_params(self) -> Dict[str, str]:
        """Query params for signed miner endpoints: signature over f"{hotkey}{timestamp}"."""
        timestamp = datetime.now(timezone.utc).isoformat()
        return {"signature": self.create_signature(f"{self.miner_hotkey}{timestamp}"), "timestamp": timestamp}

    def signed_headers(self, method: str, path: str, form: Dict[str, str]) -> Dict[str, str]:
        """v2 signature for requests that change something (the server's verify_miner_signature_v2): method, path,
        hotkey, unix timestamp, a single-use nonce and the sha256 of the key-sorted form fields."""
        ts, nonce = str(int(datetime.now(timezone.utc).timestamp())), secrets.token_hex(16)
        digest = hashlib.sha256("&".join(f"{k}={v}" for k, v in sorted(form.items())).encode()).hexdigest()
        message = f"chipforge-sn108:v2:{method.upper()}:{path}:{self.miner_hotkey}:{ts}:{nonce}:{digest}"
        return {"X-Signature-Version": "2", "X-Signature": self.create_signature(message), "X-Timestamp": ts, "X-Nonce": nonce}

    def withdraw_submission(self, challenge_id: str, submission_id: str) -> Optional[Dict]:
        """Withdraw a queued submission no validator has picked up (its attempt is refunded)."""
        path = f"/api/v1/challenges/{challenge_id}/submissions/{submission_id}/withdraw"
        form = {"hotkey": self.miner_hotkey}
        response = requests.post(f"{self.api_url}{path}", data=form, headers=self.signed_headers("POST", path, form), timeout=30)
        if response.status_code == 200:
            return response.json()
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = response.text[:200]
        logger.error(f"Could not withdraw {submission_id}: {response.status_code} {detail}")
        return None

    def calculate_file_hash(self, file_path: Path) -> str:
        """Calculate SHA256 hash of file"""
        sha256_hash = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                sha256_hash.update(chunk)
        return sha256_hash.hexdigest()
    
    def validate_solution_zip(self, zip_path: Path) -> bool:
        """Validate that the ZIP file exists and is valid"""
        try:
            if not zip_path.exists():
                logger.error(f"ZIP file not found: {zip_path}")
                return False
            
            if not zip_path.suffix.lower() == '.zip':
                logger.error(f"File must be a ZIP file: {zip_path}")
                return False
            
            file_size = zip_path.stat().st_size
            if file_size > MAX_FILE_SIZE:
                size_mb = file_size / (1024 * 1024)
                logger.error(f"File size ({size_mb:.2f} MB) exceeds maximum allowed size ({MAX_FILE_SIZE_MB} MB)")
                return False
            
            # Test if ZIP is valid
            with zipfile.ZipFile(zip_path, 'r') as zipf:
                file_list = zipf.namelist()
                logger.info(f"ZIP contains {len(file_list)} files")
                for filename in file_list[:5]:  # Show first 5 files
                    logger.debug(f"  {filename}")
                if len(file_list) > 5:
                    logger.debug(f"  ... and {len(file_list) - 5} more files")
            
            return True
            
        except Exception as e:
            logger.error(f"Error validating ZIP file: {e}")
            return False
    
    def get_active_challenge(self) -> Optional[Dict]:
        """Get active challenge information"""
        try:
            url = f"{self.api_url}/api/v1/challenges/active"
            response = requests.get(url, timeout=30)
            
            if response.status_code == 200:
                if not response.json() or response.json().get('status') == "no_active_challenge":
                    logger.info(f"Currently, No challenge is active!")
                    return None
                challenge = response.json()
                logger.info(f"Active challenge: {challenge['challenge_id']}")
                return challenge
            else:
                logger.error(f"No active challenge found: {response.status_code}")
                return None
                
        except Exception as e:
            logger.error(f"Error getting active challenge: {e}")
            return None
    
    def _remember_error(self, response) -> Dict:
        """Keep why the server refused a request: {status, code, message, retry_after}. The submission-fee
        checks answer with detail = {"code": ..., "message": ...}; everything else with a plain text."""
        code, message = None, None
        try:
            detail = response.json().get('detail')
        except (ValueError, AttributeError):
            detail = None
        if isinstance(detail, dict):
            code, message = detail.get('code'), detail.get('message') or detail.get('reason')
        elif isinstance(detail, str):
            message = detail
        try:
            retry_after = int(response.headers.get('Retry-After') or 0)
        except (TypeError, ValueError):
            retry_after = 0
        self.last_error = {"status": response.status_code, "code": code,
                           "message": message or (response.text or "")[:300], "retry_after": retry_after}
        return self.last_error

    def fee_info(self, challenge_id: str) -> Dict:
        """The subnet's submission fee as it applies to this hotkey ({"enabled": False} when there is none)."""
        try:
            response = requests.get(f"{self.api_url}/api/v1/challenges/{challenge_id}/info",
                                    params={"hotkey": self.miner_hotkey}, timeout=30)
            if response.status_code == 200:
                return response.json().get('submission_fee') or {"enabled": False}
        except Exception as e:
            logger.error(f"Error reading the submission fee: {e}")
        return {"enabled": False}

    @staticmethod
    def _paused_message(response) -> Optional[str]:
        """The subnet's message when submissions are paused (HTTP 503 with detail.paused), else None."""
        if response.status_code != 503:
            return None
        try:
            detail = response.json().get('detail')
        except ValueError:
            return None
        if isinstance(detail, dict) and detail.get('paused'):
            return str(detail.get('reason') or detail.get('message') or 'no reason given')
        return None

    def generate_submission_id(self, challenge_id: str, replaces: Optional[str] = None) -> Optional[Dict]:
        """Generate submission ID for the challenge (replaces: the queued submission it will replace)"""
        try:
            url = f"{self.api_url}/api/v1/challenges/{challenge_id}/generate-submission-id"
            
            data = {
                'hotkey': self.miner_hotkey
            }
            if replaces:
                data['replaces'] = replaces
            
            response = requests.post(url, json=data, timeout=30)
            
            if response.status_code == 200:
                result = response.json()
                logger.info(f"Generated submission ID: {result['submission_id']}")
                return result
            paused = self._paused_message(response)
            err = self._remember_error(response)
            if paused:
                logger.error(f"Submissions are paused by the subnet: {paused}. Try again later.")
            elif err["code"]:
                logger.error(f"The server refused a new submission ({err['code']}): {err['message']}")
            else:
                logger.error(f"Failed to generate submission ID: {response.status_code} - {response.text}")
            return None
                
        except Exception as e:
            logger.error(f"Error generating submission ID: {e}")
            return None
    
    def submit_solution(self, challenge_id: str, submission_data: Dict, solution_zip_path: Path,
                        replaces: Optional[str] = None, payment: Optional[str] = None) -> bool:
        """Submit solution to challenge server (replaces: a queued submission of ours it replaces;
        payment: reference of the submission-fee burn, when the subnet charges a fee)"""
        self.last_error, self.last_result = {}, {}
        try:
            url = f"{self.api_url}/api/v1/challenges/{challenge_id}/submit"
            
            # Calculate file hash
            file_hash = self.calculate_file_hash(solution_zip_path)
            
            # Create timestamp
            timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            
            # Convert timestamp to Unix format for signature
            dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
            timestamp_unix = str(int(dt.timestamp()))
            
            # Create signature message using Unix timestamp
            message = f"{challenge_id}{submission_data['challenge_nonce']}{file_hash}{submission_data['submission_id']}{timestamp_unix}"
            
            # DEBUG LOGGING
            logger.debug(f"CLIENT DEBUG:")
            logger.debug(f"  challenge_id: {challenge_id}")
            logger.debug(f"  challenge_nonce: {submission_data['challenge_nonce']}")
            logger.debug(f"  file_hash: {file_hash}")
            logger.debug(f"  submission_id: {submission_data['submission_id']}")
            logger.debug(f"  timestamp_unix: {timestamp_unix}")
            logger.debug(f"  full_message: {message}")
            
            # Hash the message
            message_hash = hashlib.sha256(message.encode('utf-8')).digest()
            logger.debug(f"  message_hash: {message_hash.hex()}")
            
            signature = self.create_signature(message)
            logger.debug(f"  signature: {signature}")
            
            # Prepare form data (still use ISO timestamp for API)
            data = {
                'hotkey': self.miner_hotkey,
                'submission_id': submission_data['submission_id'],
                'signature': signature,
                'timestamp': timestamp,  # Keep ISO format for API
                'metadata': json.dumps({
                    'solution_type': 'verilog_design',
                    'submitted_by': self.miner_hotkey,
                    'submission_tool': 'chipforge_miner_cli'
                })
            }
            if replaces:
                data['replaces'] = replaces
            if payment:
                data['payment'] = payment
            
            # Prepare file
            files = {
                'file': (solution_zip_path.name, open(solution_zip_path, 'rb'), 'application/zip')
            }
            
            logger.info(f"Submitting solution: {solution_zip_path.name}")
            logger.info(f"File size: {solution_zip_path.stat().st_size} bytes")
            logger.debug(f"File hash: {file_hash}")
            
            response = requests.post(url, data=data, files=files, timeout=120)
            
            # Close file
            files['file'][1].close()
            
            if response.status_code == 200:
                result = response.json()
                self.last_result = result
                logger.info(f"Solution submitted successfully!")
                logger.info(f"Submission ID: {result.get('submission_id')}")
                logger.info(f"Status: {result.get('status')}")
                return True
            paused = self._paused_message(response)
            err = self._remember_error(response)
            if paused:
                logger.error(f"Submissions are paused by the subnet: {paused}. Try again later.")
                return False
            if err["code"]:
                logger.error(f"The server refused the submission ({err['code']}): {err['message']}")
                return False
            logger.error(f"Failed to submit solution: {response.status_code}")
            logger.error(f"Error: {response.text}")
            return False
                
        except Exception as e:
            logger.error(f"Error submitting solution: {e}")
            self.last_error = {"status": None, "code": "no_answer", "message": str(e), "retry_after": 0}
            return False
    
    def check_submission_status(self, challenge_id: str, submission_id: str) -> Optional[Dict]:
        """Check submission status"""
        try:
            url = f"{self.api_url}/api/v1/challenges/{challenge_id}/submissions/{submission_id}/status"
            response = requests.get(url, timeout=30)
            
            if response.status_code == 200:
                status = response.json()
                logger.info(f"Submission status: {status.get('status')}")
                return status
            else:
                logger.error(f"Failed to get submission status: {response.status_code}")
                return None
                
        except Exception as e:
            logger.error(f"Error checking submission status: {e}")
            return None
    
    def get_miner_submissions(self, challenge_id: str) -> List[Dict]:
        """Get all submissions for this miner"""
        try:
            url = f"{self.api_url}/api/v1/challenges/{challenge_id}/submissions/hotkey/{self.miner_hotkey}"
            response = requests.get(url, params=self.auth_params(), timeout=30)
            
            if response.status_code == 200:
                submissions = response.json()
                logger.info(f"Found {len(submissions.get('submissions', []))} previous submissions")
                return submissions.get('submissions', [])
            else:
                logger.warning(f"Could not list submissions: {response.status_code} {response.text[:200]}")
                return []
                
        except Exception as e:
            logger.error(f"Error getting miner submissions: {e}")
            return []


    def get_evaluation_logs(self, submission_id: str) -> Optional[Dict]:
        """Full EDA logs of your own submission (the public leaderboard shows only a summary)."""
        url = f"{self.api_url}/api/v1/submissions/{submission_id}/evaluation_logs"
        response = requests.get(url, params={**self.auth_params(), "hotkey": self.miner_hotkey}, timeout=60)
        if response.status_code == 200:
            return response.json()
        logger.error(f"Could not get logs: {response.status_code} {response.text[:200]}")
        return None


    def get_reveals(self, challenge_id: Optional[str] = None) -> Optional[Dict]:
        """Reveal policy and the status of each winning design (public, no signature)."""
        params = {"challenge_id": challenge_id} if challenge_id else None
        response = requests.get(f"{self.api_url}/api/v1/public/reveals", params=params, timeout=30)
        if response.status_code == 200:
            return response.json()
        logger.error(f"Could not list reveals: {response.status_code} {response.text[:200]}")
        return None

    def download_revealed_design(self, submission_id: str) -> Optional[Dict]:
        """A revealed winning design (registered neurons only, signed). Returns
        {"content", "sha256", "filename"}; the content is checked against the server's hash."""
        url = f"{self.api_url}/api/v1/reveals/{submission_id}/download"
        response = requests.get(url, params={**self.auth_params(), "hotkey": self.miner_hotkey}, timeout=300)
        if response.status_code != 200:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text[:200]
            logger.error(f"Download refused ({response.status_code}): {detail}")
            return None
        content = response.content
        expected = response.headers.get("X-File-SHA256", "")
        actual = hashlib.sha256(content).hexdigest()
        if expected and expected != actual:
            logger.error("Downloaded file does not match the server's hash; discarded")
            return None
        return {"content": content, "sha256": actual, "filename": f"{submission_id}.zip"}


class MinerCLI:
    """Miner Command-Line Interface"""
    
    def __init__(self, config):
        self.config = config
        self.submitter = SolutionSubmitter(config)
        self.api_url = config.api_url
    
    def get_active_challenge(self) -> Optional[Dict]:
        """Get active challenge information"""
        return self.submitter.get_active_challenge()
    
    def get_challenge_info(self, challenge_id: str) -> Optional[Dict]:
        """Get detailed challenge information"""
        try:
            url = f"{self.api_url}/api/v1/challenges/{challenge_id}/info"
            response = requests.get(url, timeout=30)
            
            if response.status_code == 200:
                return response.json()
            else:
                logger.error(f"Failed to get challenge info: {response.status_code}")
                return None
        except Exception as e:
            logger.error(f"Error getting challenge info: {e}")
            return None
    
    def get_miner_submissions(self, challenge_id: Optional[str] = None) -> List[Dict]:
        """Get all submissions for this miner"""
        if challenge_id:
            return self.submitter.get_miner_submissions(challenge_id)
        else:
            # Get active challenge first
            challenge = self.get_active_challenge()
            if not challenge:
                logger.warning("No active challenge found")
                return []
            return self.submitter.get_miner_submissions(challenge['challenge_id'])
    
    def download_challenge_info(self, challenge_id: str, output_dir: Path) -> bool:
        """Download challenge information and save to file"""
        try:
            challenge_info = self.get_challenge_info(challenge_id)
            if not challenge_info:
                logger.error("Failed to retrieve challenge information")
                return False
            
            # Create output directory
            output_dir.mkdir(parents=True, exist_ok=True)
            
            # Save challenge info as JSON
            info_file = output_dir / f"challenge_{challenge_id}_info.json"
            with open(info_file, 'w') as f:
                json.dump(challenge_info, f, indent=2)
            
            logger.info(f"Challenge information saved to: {info_file}")
            
            # Challenge package (spec, testbench). Test cases stay validator-only.
            url = f"{self.api_url}/api/v1/challenges/{challenge_id}/download"
            response = requests.get(url, timeout=120)
            if response.status_code != 200:
                logger.error(f"Challenge package not available: {response.status_code} {response.text[:200]}")
                return False
            if len(response.content) > 200 * 1024 * 1024:
                logger.error("Challenge package refused: larger than 200 MB")
                return False
            package = output_dir / f"{challenge_id}.zip"
            package.write_bytes(response.content)
            logger.info(f"Challenge package downloaded to: {package}")
            try:
                with zipfile.ZipFile(package) as zf:
                    members = zf.infolist()   # zip bombs: bounded entries and size (zipfile strips '..' paths)
                    if len(members) > 10000 or sum(m.file_size for m in members) > 1024 * 1024 * 1024:
                        logger.error("Challenge package refused: too many entries or larger than 1 GB unpacked")
                        return False
                    zf.extractall(output_dir)
                logger.info(f"Extracted to: {output_dir}")
            except zipfile.BadZipFile:
                logger.warning("Downloaded package is not a valid ZIP; kept as-is")
            return True
            
        except Exception as e:
            logger.error(f"Error downloading challenge: {e}")
            return False
    
    def format_timestamp(self, timestamp_str: str) -> str:
        """Format ISO timestamp to readable format"""
        try:
            dt = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
            return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
        except:
            return timestamp_str
    
    def format_duration(self, seconds: float) -> str:
        """Format duration in seconds to human-readable format"""
        if seconds < 60:
            return f"{int(seconds)}s"
        elif seconds < 3600:
            minutes = int(seconds // 60)
            secs = int(seconds % 60)
            return f"{minutes}m {secs}s"
        else:
            hours = int(seconds // 3600)
            minutes = int((seconds % 3600) // 60)
            return f"{hours}h {minutes}m"
    
    def show_status(self):
        """Show current challenge status and miner submissions"""
        logger.info("=" * 80)
        logger.info("ChipForge Miner Status")
        logger.info("=" * 80)
        logger.info("")
        
        # Get active challenge
        challenge = self.get_active_challenge()
        if not challenge:
            logger.warning("No active challenge")
            logger.info("")
            return
        
        challenge_id = challenge['challenge_id']
        logger.info(f"📋 Active Challenge: {challenge_id}")
        
        # Get detailed challenge info
        challenge_info = self.get_challenge_info(challenge_id)
        if challenge_info:
            if 'expires_at' in challenge_info:
                expires_at = datetime.fromisoformat(
                    challenge_info['expires_at'].replace('Z', '+00:00')
                )
                remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
                if remaining > 0:
                    logger.info(f"⏰ Time Remaining: {self.format_duration(remaining)}")
                else:
                    logger.info(f"⏰ Status: Expired")
            
            if 'description' in challenge_info:
                desc = challenge_info['description']
                if len(desc) > 100:
                    desc = desc[:100] + "..."
                logger.info(f"📝 Description: {desc}")
            
            if 'winner_baseline_score' in challenge_info:
                logger.info(f"🏆 Winner Baseline Score: {challenge_info['winner_baseline_score']}")

            fee = challenge_info.get('submission_fee') or {}
            if fee.get('enabled'):
                logger.info(f"💰 Submission fee: {fee.get('amount_tao')} TAO per submission "
                            f"(details: miner_cli.py fee)")
        
        logger.info("")
        
        # Get miner submissions
        submissions = self.get_miner_submissions(challenge_id)
        logger.info(f"📤 Your Submissions ({len(submissions)}):")
        logger.info("-" * 80)
        
        if not submissions:
            logger.info("  No submissions yet")
        else:
            # Sort by submission time (most recent first)
            sorted_subs = sorted(
                submissions,
                key=lambda x: x.get('created_at') or '',
                reverse=True
            )
            
            for i, sub in enumerate(sorted_subs[:10], 1):  # Show top 10
                sub_id = sub.get('submission_id', 'N/A')
                status = sub.get('status', 'unknown')
                score = sub.get('score', None)
                submitted_at = sub.get('created_at') or ''
                
                status_emoji = {
                    'pending': '⏳',
                    'processing': '🔄',
                    'evaluated': '✅',
                    'failed': '❌',
                    'rejected': '🚫'
                }.get(status.lower(), '❓')
                
                logger.info(f"  {i}. {status_emoji} {sub_id[:16]}...")
                logger.info(f"     Status: {status}")
                if score is not None:
                    logger.info(f"     Score: {score}")
                if submitted_at:
                    logger.info(f"     Submitted: {self.format_timestamp(submitted_at)}")
                logger.info("")
        
        if len(submissions) > 10:
            logger.info(f"  ... and {len(submissions) - 10} more submissions")
        
        logger.info("=" * 80)
    
    def show_submissions(self, challenge_id: Optional[str] = None):
        """List all submissions for the miner"""
        logger.info("=" * 80)
        logger.info("ChipForge Miner Submissions")
        logger.info("=" * 80)
        logger.info("")
        
        if challenge_id:
            logger.info(f"Challenge ID: {challenge_id}")
        else:
            challenge = self.get_active_challenge()
            if challenge:
                challenge_id = challenge['challenge_id']
                logger.info(f"Active Challenge: {challenge_id}")
            else:
                logger.error("No active challenge specified or found")
                return
        
        logger.info("")
        
        submissions = self.get_miner_submissions(challenge_id)
        
        if not submissions:
            logger.info("No submissions found")
            logger.info("")
            return
        
        # Sort by submission time (most recent first)
        sorted_subs = sorted(
            submissions,
            key=lambda x: x.get('created_at') or '',
            reverse=True
        )
        
        logger.info(f"Total Submissions: {len(submissions)}")
        logger.info("-" * 80)
        logger.info("")
        
        for i, sub in enumerate(sorted_subs, 1):
            sub_id = sub.get('submission_id', 'N/A')
            status = sub.get('status', 'unknown')
            score = sub.get('score', None)
            submitted_at = sub.get('created_at') or ''
            file_hash = sub.get('file_hash', '')
            
            status_emoji = {
                'pending': '⏳',
                'processing': '🔄',
                'evaluated': '✅',
                'failed': '❌',
                'rejected': '🚫'
            }.get(status.lower(), '❓')
            
            logger.info(f"{i}. {status_emoji} Submission ID: {sub_id}")
            logger.info(f"   Status: {status}")
            if score is not None:
                logger.info(f"   Score: {score}")
            if file_hash:
                logger.info(f"   File Hash: {file_hash[:16]}...")
            if submitted_at:
                logger.info(f"   Submitted: {self.format_timestamp(submitted_at)}")
            logger.info("")
        
        logger.info("=" * 80)
    
    def download_challenge(self, output_dir: Optional[str] = None, challenge_id: Optional[str] = None):
        """Download current challenge information and files"""
        logger.info("=" * 80)
        logger.info("Download Challenge")
        logger.info("=" * 80)
        logger.info("")
        
        # Get challenge ID
        if not challenge_id:
            challenge = self.get_active_challenge()
            if not challenge:
                logger.error("No active challenge found")
                return
            challenge_id = challenge['challenge_id']
        
        logger.info(f"Challenge ID: {challenge_id}")
        
        # Determine output directory
        if output_dir:
            output_path = Path(output_dir)
        else:
            output_path = Path(f"./challenges/{challenge_id}")
        
        logger.info(f"Output Directory: {output_path}")
        logger.info("")
        
        if self.download_challenge_info(challenge_id, output_path):
            logger.info("✅ Challenge downloaded successfully")
        else:
            logger.error("Failed to download challenge")
            sys.exit(1)
        
        logger.info("=" * 80)
    
    def show_logs(self, submission_id: str, output_dir: Optional[str] = None):
        """Save each validator's full evaluation log of your submission and print the notes."""
        data = self.submitter.get_evaluation_logs(submission_id)
        if not data:
            sys.exit(1)
        out = Path(output_dir or f"./evaluation_logs/{submission_id}")
        out.mkdir(parents=True, exist_ok=True)
        if not data["validations"]:
            logger.info("No completed evaluations yet")
            return
        for v in data["validations"]:
            path = out / f"{v['validator_hotkey']}.json"
            try:
                content = json.dumps(json.loads(v["evaluation_details"] or "null"), indent=2)
            except (TypeError, ValueError):
                content = v["evaluation_details"] or ""
            path.write_text(content)
            logger.info(f"Validator {v['validator_hotkey'][:12]}...  score={v['overall_score']}  "
                        f"{(v['evaluation_notes'] or '').strip()[:200]}")
            logger.info(f"  full log: {path}")

    def show_reveals(self, challenge_id: Optional[str] = None):
        """Reveal policy and which winning designs can be downloaded."""
        data = self.submitter.get_reveals(challenge_id)
        if not data:
            sys.exit(1)
        policy = data["policy"]
        if not policy["enabled"]:
            logger.info("Design reveals are turned off on this subnet")
        else:
            delay = policy["delay_hours"]
            logger.info(f"Reveal policy: {'after ' + format(delay, 'g') + 'h' if delay is not None else 'no timed reveal'}"
                        f"{', immediately when overtaken' if policy['on_dethrone'] else ''}"
                        f"{', all winners at challenge end' if policy['at_challenge_end'] else ''}"
                        f"{', chain-confirmed winners only' if policy['require_chain_confirmation'] else ''}")
        if not data["designs"]:
            logger.info("No winning designs for this challenge yet")
        for d in data["designs"]:
            when = "available now" if d["revealed"] else (
                f"reveals {self.format_timestamp(d['reveal_at'])}" if d["reveal_at"] else d["reason"].replace("_", " "))
            logger.info(f"#{d['position']} {d['submission_id']}  UID {d['miner_uid']}  score {d['achieved_score']}  -> {when}")

    def download_reveal(self, submission_id: str, output_dir: Optional[str] = None):
        """Download a revealed winning design (your hotkey must be registered on the subnet)."""
        result = self.submitter.download_revealed_design(submission_id)
        if not result:
            sys.exit(1)
        out = Path(output_dir or "./revealed_designs")
        out.mkdir(parents=True, exist_ok=True)
        path = out / result["filename"]
        path.write_bytes(result["content"])
        logger.info(f"Saved {path} ({len(result['content']):,} bytes, sha256 {result['sha256'][:16]}...)")

    def changeable_submissions(self, challenge_id: str) -> List[Dict]:
        """Our submissions that can still be replaced or withdrawn (queued, no validator has touched them). Servers
        that do not say (no 'changeable' field): every pending one."""
        subs = self.submitter.get_miner_submissions(challenge_id)
        if any('changeable' in s for s in subs):
            return [s for s in subs if s.get('changeable')]
        return [s for s in subs if str(s.get('status', '')).lower() == 'pending']

    def withdraw(self, submission_id: Optional[str] = None, challenge_id: Optional[str] = None, yes: bool = False):
        """Withdraw a queued submission (submission_id, or our only pending one): it leaves the competition and the
        attempt is refunded."""
        logger.info("=" * 80)
        logger.info("Withdraw Queued Submission")
        logger.info("=" * 80)
        if not challenge_id:
            challenge = self.get_active_challenge()
            if not challenge:
                logger.error("No active challenge found")
                sys.exit(1)
            challenge_id = challenge['challenge_id']
        if not submission_id:
            queued = self.changeable_submissions(challenge_id)
            if len(queued) != 1:
                logger.error(f"You have {len(queued)} submissions that can still be withdrawn (queued, not picked up "
                             f"by a validator): give the one to withdraw with --submission-id")
                for s in queued:
                    logger.error(f"  {s.get('submission_id')}")
                sys.exit(1)
            submission_id = queued[0].get('submission_id')
        logger.info(f"Challenge ID: {challenge_id}")
        logger.info(f"Withdrawing: {submission_id}")
        logger.info("It leaves the competition for good and your attempt is refunded. Only possible while no validator")
        logger.info("has picked it up.")
        if not yes and not sys.stdin.isatty():
            logger.error("Not withdrawn: no terminal to confirm in. Run it again with --yes.")
            sys.exit(1)
        if not yes and input("Type 'withdraw' to confirm: ").strip().lower() != "withdraw":
            logger.info("Not withdrawn.")
            return
        out = self.submitter.withdraw_submission(challenge_id, submission_id)
        if not out:
            sys.exit(1)
        left = out.get('remaining_submissions')
        logger.info(f"✅ Withdrawn. Submissions left: {'no limit' if isinstance(left, int) and left > 100000 else left}, "
                    f"withdrawals left this challenge: {out.get('withdrawals_left')}")
        if out.get('fee_credit'):
            logger.info(f"💰 Your submission fee came back as a credit (it pays for your next submission; "
                        f"expires {str(out['fee_credit'].get('expires_at'))[:10]}).")
        logger.info("=" * 80)

    # ------------------------------------------------------------------ submission fee

    def show_fee(self, challenge_id: Optional[str] = None):
        """The subnet's submission fee, your credits and the payments made from this machine."""
        logger.info("=" * 80)
        logger.info("Submission Fee")
        logger.info("=" * 80)
        if not challenge_id:
            challenge = self.get_active_challenge()
            if not challenge:
                logger.error("No active challenge found")
                return
            challenge_id = challenge['challenge_id']
        fee = self.submitter.fee_info(challenge_id)
        if not fee.get('enabled'):
            logger.info("This subnet charges no submission fee right now.")
        else:
            cap = fee.get('max_submissions_per_hotkey')
            logger.info(f"Fee:        {fee.get('amount_tao')} TAO per submission (not refunded; a replacement is free)")
            logger.info(f"Paid how:   you burn it: the fee buys subnet {fee.get('netuid')} alpha and burns it "
                        f"(network: {fee.get('network')}). Nobody receives it")
            burned = fee.get('burned') or {}
            if burned:
                logger.info(f"Burned:     {burned.get('tao')} TAO so far by all miners ({burned.get('alpha')} alpha, "
                            f"{burned.get('submissions')} submissions)")
            logger.info(f"Pay from:   {fee.get('pay_from')}")
            logger.info(f"Use within: {fee.get('max_age_hours')} hours of paying")
            logger.info(f"Limit:      {'%s submissions per hotkey' % cap if cap else 'no cap on submissions'}"
                        f"{', one design at a time' if fee.get('one_at_a_time') else ''}")
            logger.info(f"Credits:    {fee.get('credits_available', 0)} (a credit pays for one submission)")
            logger.info("")
            logger.info("`miner_cli.py submit <zip>` burns it from your coldkey and submits. Burned it yourself?")
            logger.info("  miner_cli.py submit <zip> --payment <block number>-<extrinsic index>")
        rows = FeePayments().all()
        mine = [r for r in rows if r.get('hotkey') == self.submitter.miner_hotkey]
        if mine:
            logger.info("")
            logger.info(f"Payments made from this machine ({FEE_STORE}):")
            for r in mine[-20:]:
                logger.info(f"  {r.get('reference'):<14} {r.get('amount_tao')} TAO  {r.get('network'):<7} "
                            f"{(r.get('paid_at') or '')[:19]}  {r.get('status')}"
                            f"{'  ' + r['note'] if r.get('note') else ''}")
        logger.info("=" * 80)

    def check_where_the_fee_goes(self, network: str, netuid) -> int:
        """Before any TAO is spent: the network and the subnet the server names must be the ones you mean.
        Returns the subnet to burn for; exits (nothing paid) when something is off. A server set up wrongly,
        or one that was taken over, must not make this CLI spend real TAO on another network or subnet."""
        api_url = (getattr(self.config, 'api_url', '') or '').rstrip('/')
        asked = (getattr(self.config, 'network', None) or '').strip().lower()
        if asked and asked not in NETWORK_NAMES:
            logger.error(f"--network {asked}: not a network this CLI pays on (finney or test). Nothing was paid.")
            sys.exit(1)
        mine = NETWORK_NAMES.get(asked) or ("finney" if api_url == MAINNET_API_URL else None)
        theirs = NETWORK_NAMES.get(str(network).strip().lower())
        if mine is None:
            logger.error(f"{api_url} is not the ChipForge mainnet server, and it says the fee is paid on "
                         f"'{network}'. Say which network you mean to pay on: --network test (or --network "
                         f"finney for real TAO). Nothing was paid.")
            sys.exit(1)
        if theirs != mine:
            logger.error(f"The server says the fee is paid on '{network}', but you are paying on '{mine}'"
                         + ("" if asked else f" (the default for {MAINNET_API_URL})")
                         + ". Not paying: check --api_url and --network. Nothing was paid.")
            sys.exit(1)
        try:
            subnet = int(netuid)
            if isinstance(netuid, bool) or subnet < 1 or subnet > 65535:
                raise ValueError
        except (TypeError, ValueError):
            logger.error(f"The server names no subnet to burn the fee for ({netuid!r}). Nothing was paid.")
            sys.exit(1)
        named = getattr(self.config, 'netuid', None)
        expected = int(named) if named is not None else (MAINNET_NETUID if mine == "finney" else None)
        if expected is not None and subnet != expected:
            logger.error(f"The server asks you to burn the fee for subnet {subnet}, not subnet {expected}"
                         + ("" if named is not None else " (ChipForge on mainnet)")
                         + f". Not paying. If that is right, run again with --netuid {subnet}. Nothing was paid.")
            sys.exit(1)
        return subnet

    def settle_fee(self, fee: Dict, payment: Optional[str], yes: bool) -> Optional[str]:
        """What pays for this submission: the reference to send with it, or None for one of your credits.
        Order: --payment, a credit, a burn saved from an upload that failed, a new burn (asks first)."""
        amount, netuid, network = fee.get('amount_tao'), fee.get('netuid'), fee.get('network') or 'finney'
        logger.info(f"Submission fee: {amount} TAO, burned for subnet {netuid} ({network})")
        if payment:
            logger.info(f"Using the payment you gave: {payment}")
            return payment
        credits = int(fee.get('credits_available') or 0)
        if credits > 0:
            logger.info(f"Using one of your {credits} credit(s): nothing to pay.")
            return None
        if fee.get('method') != 'burn':
            logger.error("This server asks for the fee in a way this CLI does not know (it only burns it). "
                         "Update the CLI. Nothing was paid.")
            sys.exit(1)
        subnet = self.check_where_the_fee_goes(network, netuid)
        store = FeePayments()
        saved = store.unused(network, self.submitter.miner_hotkey, subnet, int(fee.get('amount_rao') or 0),
                             float(fee.get('max_age_hours') or 72))
        if saved:
            logger.info(f"Using your burn {saved[0]['reference']} from {saved[0]['paid_at'][:19]} "
                        f"(it has not paid for a submission yet): nothing new to pay.")
            return saved[0]['reference']
        if float(amount) > MAX_FEE_TAO:
            logger.error(f"The server asks {amount} TAO, more than this CLI pays for one submission "
                         f"({MAX_FEE_TAO:g} TAO). If that is right, set MAX_SUBMISSION_FEE_TAO higher.")
            sys.exit(1)
        coldkey = self.submitter.wallet.coldkeypub.ss58_address
        logger.info(f"About to burn {amount} TAO from your coldkey {coldkey} on '{network}': it buys subnet "
                    f"{subnet} alpha and burns it in one step. Nobody receives it.")
        logger.info("A burn can't be undone or refunded. (Paying from another machine? Make the add_stake_burn "
                    "call yourself and use --payment.)")
        if not yes:
            if not sys.stdin.isatty():
                logger.error("Not paying without confirmation: run again with --yes, or burn it yourself and use --payment.")
                sys.exit(1)
            if input(f"Burn {amount} TAO now? [y/N] ").strip().lower() not in ("y", "yes"):
                logger.info("Not paid, nothing submitted.")
                sys.exit(1)
        logger.info("Sending the burn and waiting for the block to be finalized (about half a minute)...")
        try:
            reference = pay_submission_fee(self.submitter.wallet, fee, network=network, netuid=subnet,
                                           chain_endpoint=getattr(self.config, 'chain_endpoint', None))
        except FeePaymentError as e:
            logger.error(str(e))
            sys.exit(1)
        store.add(reference, network, self.submitter.miner_hotkey, subnet, amount)
        logger.info(f"✅ Burned. Payment reference: {reference} (saved in {FEE_STORE})")
        return reference

    def submit_with_fee(self, challenge_id: str, submission_data: Dict, solution_path: Path, replaces: Optional[str],
                        payment_ref: Optional[str], network: str) -> bool:
        """Upload, waiting when the server has not seen the payment's block as finalized yet (or can't read
        the chain for a moment), and keep the local record of the payment right."""
        store, waits = FeePayments(), 0
        while True:
            ok = self.submitter.submit_solution(challenge_id, submission_data, solution_path,
                                                replaces=replaces, payment=payment_ref)
            err = self.submitter.last_error
            if ok or err.get('code') not in ("not_finalized", "chain_unavailable", "busy") or waits >= 8:
                break
            waits += 1
            pause = min(max(int(err.get('retry_after') or 15), 5), 60)
            logger.info(f"Nothing was used up. Trying again in {pause} s ({waits}/8)...")
            time.sleep(pause)
        if not payment_ref:
            return ok
        if ok:
            store.mark(payment_ref, network, "used", (self.submitter.last_result or {}).get('submission_id') or "")
        elif err.get('code') in FEE_FINAL_REFUSALS:
            store.mark(payment_ref, network, "used" if err.get('code') == "already_used" else "refused",
                       err.get('code') or "")
            if err.get('code') != "already_used":
                logger.error(f"Your payment {payment_ref} was refused. If you did pay, send this reference and your "
                             f"hotkey to the subnet team: they can check it on chain and give you a credit.")
        elif err.get('code') == "no_answer":
            logger.error(f"The server did not answer, so the submission may or may not have been accepted. Check "
                         f"`miner_cli.py submissions` before you submit again. Your payment {payment_ref} is "
                         f"remembered: if it was not used, your next submit uses it.")
        else:
            logger.error(f"Your payment {payment_ref} was NOT used up. Submit again and it pays for that "
                         f"submission (this machine remembers it; from another machine use --payment {payment_ref}).")
        return ok

    def submit_solution(self, solution_file: str, challenge_id: Optional[str] = None, 
                       check_status: bool = False, dry_run: bool = False, replace: bool = False,
                       replaces: Optional[str] = None, payment: Optional[str] = None, yes: bool = False):
        """Submit a solution file. replace=True: replace a queued submission (replaces, or our only queued one).
        payment: reference of a fee burn you already made; yes: burn the fee without asking"""
        logger.info("=" * 80)
        logger.info("Replace Queued Submission" if replace else "Submit Solution")
        logger.info("=" * 80)
        logger.info("")
        
        solution_path = Path(solution_file)
        if not solution_path.exists():
            logger.error(f"Solution file not found: {solution_file}")
            sys.exit(1)
        
        file_size = solution_path.stat().st_size
        size_mb = file_size / (1024 * 1024)
        
        logger.info(f"Solution File: {solution_path}")
        logger.info(f"File Size: {file_size:,} bytes ({size_mb:.2f} MB)")
        
        if file_size > MAX_FILE_SIZE:
            logger.error(f"File size ({size_mb:.2f} MB) exceeds maximum allowed size ({MAX_FILE_SIZE_MB} MB)")
            logger.error("Please reduce the file size and try again.")
            sys.exit(1)
        
        logger.info("")
        
        # Get challenge ID
        if not challenge_id:
            challenge = self.get_active_challenge()
            if not challenge:
                logger.error("No active challenge found")
                sys.exit(1)
            challenge_id = challenge['challenge_id']
        
        logger.info(f"Challenge ID: {challenge_id}")
        logger.info("")
        
        # Check previous submissions if requested
        if check_status:
            logger.info("Previous submissions:")
            submissions = self.submitter.get_miner_submissions(challenge_id)
            if submissions:
                for sub in submissions:
                    logger.info(f"  ID: {sub.get('submission_id')} - Status: {sub.get('status')} - Score: {sub.get('score', 'N/A')}")
            else:
                logger.info("  No previous submissions found")
            logger.info("")
        
        # Validate ZIP
        if not self.submitter.validate_solution_zip(solution_path):
            logger.error("Solution ZIP validation failed")
            sys.exit(1)
        
        if dry_run:
            logger.info("✅ Dry run completed. ZIP validated successfully.")
            logger.info(f"   File: {solution_path}")
            logger.info("=" * 80)
            return
        
        # Replacing: which queued submission (the only one still queued, unless given)
        if replace and not replaces:
            queued = self.changeable_submissions(challenge_id)
            if len(queued) != 1:
                logger.error(f"You have {len(queued)} submissions that can still be replaced (queued, not picked up "
                             f"by a validator): give the one to replace with --submission-id")
                for s in queued:
                    logger.error(f"  {s.get('submission_id')}")
                sys.exit(1)
            replaces = queued[0].get('submission_id')
        if replace:
            logger.info(f"Replacing: {replaces} (it keeps its place in the queue; only possible while no validator "
                        f"has picked it up)")
            logger.info("")

        # Generate submission ID
        logger.info("Generating submission ID...")
        submission_data = self.submitter.generate_submission_id(challenge_id, replaces=replaces if replace else None)
        if not submission_data:
            logger.error("Failed to generate submission ID")
            sys.exit(1)
        
        logger.info(f"Submission ID: {submission_data['submission_id']}")
        logger.info("")

        # Submission fee (only when the subnet charges one; a replacement is free). The server has already
        # run its checks (quota, cooldown, window, one design at a time) when it gave us the ID, so we pay
        # only for an upload it is ready to take.
        fee = submission_data.get('submission_fee') or {}
        fee_due = bool(fee.get('enabled')) and not fee.get('free')
        payment_ref = self.settle_fee(fee, payment, yes) if fee_due else None
        if fee_due:
            logger.info("")
        
        # Submit solution
        logger.info("Submitting solution...")
        success = self.submit_with_fee(challenge_id, submission_data, solution_path,
                                       replaces if replace else None, payment_ref, fee.get('network') or 'finney')
        
        if success:
            logger.info("✅ Solution submitted successfully!")
            paid = (self.submitter.last_result or {}).get('payment')
            if paid:
                logger.info(f"Paid with: {'a credit' if paid.get('kind') == 'credit' else 'payment ' + str(paid.get('reference'))}"
                            f" (credits left: {paid.get('credits_left', 0)})")
            logger.info("")
            
            # Check status
            status = self.submitter.check_submission_status(
                challenge_id,
                submission_data['submission_id']
            )
            if status:
                logger.info(f"Status: {status.get('status', 'unknown')}")
        else:
            logger.error("Failed to submit solution")
            sys.exit(1)
        
        logger.info("=" * 80)


def main():
    """Main CLI entry point"""
    parser = argparse.ArgumentParser(
        description="ChipForge Miner CLI Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  miner_cli.py status
  miner_cli.py submissions
  miner_cli.py download
  miner_cli.py submit solution.zip
  miner_cli.py fee
        """
    )
    
    # Common arguments: accepted before the subcommand and after it
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--wallet.name", type=str,
                        default=os.getenv("MINER_WALLET_NAME") or os.getenv("WALLET_NAME") or "default",
                        help="Wallet name (default: MINER_WALLET_NAME from .env, else 'default')")
    common.add_argument("--wallet.hotkey", type=str, default=os.getenv("MINER_HOTKEY", "default"),
                        help="Wallet hotkey (default: MINER_HOTKEY from .env, else 'default')")
    common.add_argument("--wallet.path", type=str,
                        default=(os.getenv("MINER_WALLET_DIR") or os.getenv("WALLET_PATH")
                                 or os.getenv("BT_WALLET_PATH") or "~/.bittensor/wallets"),
                        help="Wallet directory (default: MINER_WALLET_DIR from .env, else ~/.bittensor/wallets)")
    common.add_argument("--api_url", type=str, default=os.getenv("CHALLENGE_API_URL", "https://api.chipforge.io"),
                        help="Challenge server API URL (default: CHALLENGE_API_URL or https://api.chipforge.io)")
    common.add_argument("--chain_endpoint", type=str, default=os.getenv("SUBTENSOR_CHAIN_ENDPOINT") or None,
                        help="Your own node (ws://...) to pay the submission fee through (default: the public "
                             "endpoint of the network)")
    common.add_argument("--network", type=str, default=os.getenv("SUBMISSION_FEE_NETWORK") or None,
                        help="Network the submission fee is burned on: finney or test. Default: finney for "
                             f"{MAINNET_API_URL}; for any other server you have to say it. The CLI never pays on "
                             "a network other than this one, whatever the server says")
    common.add_argument("--netuid", type=int, default=(int(os.environ["SUBMISSION_FEE_NETUID"])
                                                       if os.getenv("SUBMISSION_FEE_NETUID") else None),
                        help="The subnet whose alpha the fee buys and burns. Default on mainnet: "
                             f"{MAINNET_NETUID} (the CLI refuses any other); on the test network: the one the "
                             "server names")
    # Subcommand copies default to SUPPRESS so they don't overwrite values given before the subcommand
    sub_common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    for action in common._actions:
        sub_common.add_argument(*action.option_strings, type=action.type, help=action.help)
    for action in common._actions:
        parser._add_action(action)

    # Subcommands
    subparsers = parser.add_subparsers(dest='command', help='Command to execute')
    
    # Status command
    status_parser = subparsers.add_parser('status', parents=[sub_common], help='Show current challenge and submissions')
    
    # Submissions command
    submissions_parser = subparsers.add_parser('submissions', parents=[sub_common], help='List all submissions')
    submissions_parser.add_argument('--challenge_id', type=str, help='Challenge ID (default: active challenge)')
    
    # Download command
    download_parser = subparsers.add_parser('download', parents=[sub_common], help='Download current challenge')
    download_parser.add_argument('--output', '-o', type=str, help='Output directory (default: ./challenges/<challenge_id>)')
    download_parser.add_argument('--challenge_id', type=str, help='Challenge ID (default: active challenge)')
    
    # Logs command
    logs_parser = subparsers.add_parser('logs', parents=[sub_common], help='Save the full evaluation logs of your submission')
    logs_parser.add_argument('submission_id', type=str, help='Submission ID')
    logs_parser.add_argument('--output', '-o', type=str, help='Output directory (default: ./evaluation_logs/<submission_id>)')

    # Reveal commands
    reveals_parser = subparsers.add_parser('reveals', parents=[sub_common], help='Show the reveal policy and which winning designs are available')
    reveals_parser.add_argument('--challenge_id', type=str, help='Challenge ID (default: active challenge)')
    reveal_dl_parser = subparsers.add_parser('reveal-download', parents=[sub_common], help='Download a revealed winning design (registered neurons only)')
    reveal_dl_parser.add_argument('submission_id', type=str, help='Submission ID of the winning design')
    reveal_dl_parser.add_argument('--output', '-o', type=str, help='Output directory (default: ./revealed_designs)')

    # Submit command
    submit_parser = subparsers.add_parser('submit', parents=[sub_common], help='Submit solution file')
    submit_parser.add_argument('file', type=str, help='Path to solution ZIP file')
    submit_parser.add_argument('--challenge_id', type=str, help='Challenge ID (default: active challenge)')
    submit_parser.add_argument('--check_status', action='store_true', help='Check status of previous submissions')
    submit_parser.add_argument('--dry_run', action='store_true', help='Validate ZIP but don\'t submit')
    submit_parser.add_argument('--payment', type=str, default=None,
                               help='Submission fee: reference of a burn (add_stake_burn) you already made, '
                                    '<block number>-<extrinsic index> (default: burn from your coldkey now)')
    submit_parser.add_argument('--yes', action='store_true', help='Burn the submission fee without asking')

    # Fee command: the submission fee, your credits, payments made from this machine
    fee_parser = subparsers.add_parser('fee', parents=[sub_common],
                                       help='Show the submission fee, your credits and your payments')
    fee_parser.add_argument('--challenge_id', type=str, help='Challenge ID (default: active challenge)')

    # Replace command: a queued submission no validator has picked up yet, keeping its place in the queue
    replace_parser = subparsers.add_parser('replace', parents=[sub_common],
                                           help='Replace your queued submission (keeps its place in the queue)')
    replace_parser.add_argument('file', type=str, help='Path to the new solution ZIP file')
    replace_parser.add_argument('--submission-id', dest='replace_id', type=str,
                                help='Submission to replace (default: your only pending one)')
    replace_parser.add_argument('--challenge_id', type=str, help='Challenge ID (default: active challenge)')

    # Withdraw command: a queued submission no validator has picked up yet; the attempt is refunded
    withdraw_parser = subparsers.add_parser('withdraw', parents=[sub_common],
                                            help='Withdraw your queued submission (your attempt is refunded)')
    withdraw_parser.add_argument('--submission-id', dest='withdraw_id', type=str,
                                 help='Submission to withdraw (default: your only pending one)')
    withdraw_parser.add_argument('--challenge_id', type=str, help='Challenge ID (default: active challenge)')
    withdraw_parser.add_argument('--yes', action='store_true', help='Do not ask for confirmation')
    
    args = parser.parse_args()
    
    if not args.command:
        parser.print_help()
        sys.exit(1)
    
    try:
        # Create config object
        config = type('Config', (), {
            'wallet': type('Wallet', (), {
                'name': getattr(args, 'wallet.name'),
                'hotkey': getattr(args, 'wallet.hotkey'),
                'path': os.path.expanduser(getattr(args, 'wallet.path')),
            })(),
            'api_url': args.api_url.rstrip('/'),
            'chain_endpoint': getattr(args, 'chain_endpoint', None),
            'network': getattr(args, 'network', None),
            'netuid': getattr(args, 'netuid', None),
        })()
        
        # Initialize CLI
        cli = MinerCLI(config)
        
        # Execute command
        if args.command == 'status':
            cli.show_status()
        elif args.command == 'submissions':
            cli.show_submissions(challenge_id=getattr(args, 'challenge_id', None))
        elif args.command == 'download':
            cli.download_challenge(
                output_dir=getattr(args, 'output', None),
                challenge_id=getattr(args, 'challenge_id', None)
            )
        elif args.command == 'logs':
            cli.show_logs(args.submission_id, output_dir=getattr(args, 'output', None))
        elif args.command == 'reveals':
            cli.show_reveals(challenge_id=getattr(args, 'challenge_id', None))
        elif args.command == 'reveal-download':
            cli.download_reveal(args.submission_id, output_dir=getattr(args, 'output', None))
        elif args.command == 'submit':
            cli.submit_solution(
                solution_file=args.file,
                challenge_id=getattr(args, 'challenge_id', None),
                check_status=getattr(args, 'check_status', False),
                dry_run=getattr(args, 'dry_run', False),
                payment=getattr(args, 'payment', None),
                yes=getattr(args, 'yes', False)
            )
        elif args.command == 'fee':
            cli.show_fee(challenge_id=getattr(args, 'challenge_id', None))
        elif args.command == 'replace':
            cli.submit_solution(
                solution_file=args.file,
                challenge_id=getattr(args, 'challenge_id', None),
                replace=True,
                replaces=getattr(args, 'replace_id', None)
            )
        elif args.command == 'withdraw':
            cli.withdraw(submission_id=getattr(args, 'withdraw_id', None),
                         challenge_id=getattr(args, 'challenge_id', None), yes=getattr(args, 'yes', False))
        else:
            parser.print_help()
            sys.exit(1)
    
    except KeyboardInterrupt:
        logger.info("\n\nOperation cancelled by user")
        sys.exit(1)
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()


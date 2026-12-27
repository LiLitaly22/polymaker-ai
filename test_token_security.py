import unittest
from token_security import TOKEN_PROGRAM, TOKEN_2022_PROGRAM, inspect_token_security

MINT="So11111111111111111111111111111111111111112"
CREATOR="11111111111111111111111111111111"

def response(owner=TOKEN_PROGRAM, mint_auth=None, freeze_auth=None, extensions=None):
    return {"value":{"owner":owner,"data":{"parsed":{"type":"mint","info":{
        "mintAuthority":mint_auth,"freezeAuthority":freeze_auth,
        "extensions": extensions if extensions is not None else []
    }}}}}

class TokenSecurityTests(unittest.TestCase):
    def inspect(self, mint_info, creator_rows=None):
        def rpc(method, params):
            if method=="getAccountInfo": return mint_info
            if method=="getTokenAccountsByOwner": return {"value": creator_rows or []}
            raise AssertionError(method)
        return inspect_token_security(rpc,MINT,CREATOR)

    def test_revoked_authorities_pass_for_classic_token(self):
        self.assertTrue(self.inspect(response())["ok"])

    def test_active_mint_authority_blocks(self):
        result=self.inspect(response(mint_auth=CREATOR))
        self.assertFalse(result["ok"])
        self.assertIn("mint_authority_active",result["reason"])

    def test_active_freeze_authority_blocks(self):
        result=self.inspect(response(freeze_auth=CREATOR))
        self.assertFalse(result["ok"])
        self.assertIn("freeze_authority_active",result["reason"])

    def test_permanent_delegate_blocks(self):
        result=self.inspect(response(TOKEN_2022_PROGRAM,extensions=[
            {"extension":"permanentDelegate","state":{"delegate":CREATOR}}
        ]))
        self.assertFalse(result["ok"])

    def test_transfer_fee_and_hook_block(self):
        result=self.inspect(response(TOKEN_2022_PROGRAM,extensions=[
            {"extension":"transferFeeConfig"},{"extension":"transferHook"}
        ]))
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["blocked_extensions"]),2)

    def test_unknown_extension_blocks(self):
        result=self.inspect(response(TOKEN_2022_PROGRAM,extensions=[
            {"extension":"futureUnknownControl"}
        ]))
        self.assertFalse(result["ok"])

    def test_missing_creator_holdings_fails_closed(self):
        def rpc(method, params):
            if method=="getAccountInfo": return response()
            return {}
        self.assertFalse(inspect_token_security(rpc,MINT,CREATOR)["ok"])

if __name__=="__main__":
    unittest.main()

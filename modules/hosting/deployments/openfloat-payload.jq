if type == "object"
  and (keys | sort == ["repository", "sha"])
  and .repository == "getopenfloat/openfloat"
  and (.sha | type == "string" and test("^[0-9a-f]{40}$"))
then .
else error("invalid OpenFloat deployment payload")
end

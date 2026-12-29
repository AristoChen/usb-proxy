#include <math.h>
#include <stdexcept>
#include <stdlib.h>

#include "misc.h"

std::string hexToAscii(std::string input) {
	std::string output = input;
	size_t pos = output.find("\\x");
	while (pos != std::string::npos) {
		std::string substr = output.substr(pos + 2, 2);

		std::istringstream iss(substr);
		iss.flags(std::ios::hex);
		int i;
		iss >> i;
		output = output.replace(pos, 4, 1, char(i));
		pos = output.find("\\x");
	}
	return output;
}

int hexToDecimal(int input) {
	int output = 0;
	int i = 0;
	while (input != 0) {
		output += (input % 10) * pow(16, i);
		input /= 10;
		i++;
	}
	return output;
}

// A value in a rule: hex digits, as a number (81) or as a string ("81" or
// "0x81"). Only a string can hold the digits a-f.
int hexToDecimal(const Json::Value &input) {
	if (!input.isString())
		return hexToDecimal(input.asInt());

	std::string digits = input.asString();
	char *end;
	long output = strtol(digits.c_str(), &end, 16);
	// No field of a rule is wider than 16 bits.
	if (digits.empty() || *end || output < 0 || output > 0xffff)
		throw std::invalid_argument("\"" + digits + "\"");
	return output;
}

#include "test_util.h"

int main() {
    testsuite::testProtocol();
    testsuite::testCore();
    testsuite::testSession();
    testsuite::testSendInputBackend();
    testsuite::testHidDriverBackend();
    const testutil::Totals& totals = testutil::totals();
    std::printf("hidbridge tests: %d checks, %d failures\n", totals.checks, totals.failures);
    return totals.failures == 0 ? 0 : 1;
}

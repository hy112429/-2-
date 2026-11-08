package com.touguang.center.service;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;
import com.touguang.center.common.BusinessException;
import com.touguang.center.entity.*;
import com.touguang.center.repository.mapper.*;
import java.time.Duration;
import java.util.List;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.ValueOperations;
import org.springframework.security.crypto.password.PasswordEncoder;

class IdentityWhiteboxTest {
    UserMapper users; ClientMapper clients; IdentityMapper identities;
    StringRedisTemplate redis; ValueOperations<String,String> values;
    PasswordEncoder passwords; AuthService auth; UserEntity user;
    static final String TOKEN = "x".repeat(43), MACHINE = "a".repeat(64);

    @BeforeEach @SuppressWarnings("unchecked") void setup() {
        users=mock(UserMapper.class); clients=mock(ClientMapper.class); identities=mock(IdentityMapper.class);
        redis=mock(StringRedisTemplate.class); values=mock(ValueOperations.class); passwords=mock(PasswordEncoder.class);
        when(redis.opsForValue()).thenReturn(values);
        auth=new AuthService(users,clients,identities,redis,passwords,1);
        user=new UserEntity();user.setId(7L);user.setUsername("fixture");user.setStatus("ACTIVE");user.setPasswordHash("fixture-hash");
        when(users.selectOne(any())).thenReturn(user);when(users.selectById(7L)).thenReturn(user);
        when(passwords.matches("fixture-password", "fixture-hash")).thenReturn(true);
        when(identities.rolesForUser(7L)).thenReturn(List.of("READ_ONLY"));
        when(identities.permissionsForUser(7L)).thenReturn(List.of("roles:read"));
    }
    ClientEntity bound() {
        ClientEntity c=new ClientEntity();c.setId(3L);c.setStatus("BOUND");c.setBoundUserId(7L);return c;
    }
    @Test void invalidPasswordCreatesNoSession() {
        assertThrows(AuthService.InvalidLoginException.class,()->auth.login("fixture","wrong",MACHINE));
        verifyNoInteractions(values);
    }
    @Test void disabledUserCreatesNoSession() {
        user.setStatus("DISABLED");
        assertThrows(AuthService.InvalidLoginException.class,()->auth.login("fixture","fixture-password",MACHINE));
        verifyNoInteractions(values);
    }
    @Test void ordinaryUserRequiresBoundMachine() {
        assertThrows(AuthService.ClientBindingException.class,()->auth.login("fixture","fixture-password",null));
        assertThrows(AuthService.ClientBindingException.class,()->auth.login("fixture","fixture-password",MACHINE));
        verifyNoInteractions(values);
    }
    @Test void administratorCanBootstrapAndOnlyTokenHashIsStored() {
        when(identities.rolesForUser(7L)).thenReturn(List.of("ADMIN"));
        var result=auth.login("fixture","fixture-password",null);
        assertEquals(43,result.token().length());assertEquals(300,result.expiresInSeconds());
        var key=ArgumentCaptor.forClass(String.class);
        verify(values).set(key.capture(),eq("7:-"),eq(Duration.ofSeconds(300)));
        assertTrue(key.getValue().matches("tg:center:session:[a-f0-9]{64}"));
        assertFalse(key.getValue().contains(result.token()));
    }
    @Test void machineSessionRequiresHeaderAndCurrentBinding() {
        when(values.get(anyString())).thenReturn("7:"+MACHINE);
        when(clients.findByMachineId(MACHINE)).thenReturn(bound());
        assertNull(auth.authenticate(TOKEN,null));
        assertNull(auth.authenticate(TOKEN,"b".repeat(64)));
        assertEquals(7L,auth.authenticate(TOKEN,MACHINE).id());
        when(clients.findByMachineId(MACHINE)).thenReturn(null);
        assertNull(auth.authenticate(TOKEN,MACHINE));
    }
    @Test void disabledUserSessionIsRejected() {
        when(values.get(anyString())).thenReturn("7:-");user.setStatus("DISABLED");
        assertNull(auth.authenticate(TOKEN,null));
    }
    @Test void invalidTokenDoesNotReadRedis() {
        assertNull(auth.authenticate("not-a-token",null));verifyNoInteractions(values);
    }
    @Test void malformedSessionIsRejected() {
        for(String value:List.of("garbage","abc:-","999999999999999999999999999999:-")) {
            when(values.get(anyString())).thenReturn(value);
            assertNull(auth.authenticate(TOKEN,null));
        }
    }
    @Test void logoutRevokesHashedToken() {
        auth.logout(TOKEN);verify(redis).delete(matches("tg:center:session:[a-f0-9]{64}"));
    }
    @Test void bindingRejectsDifferentUserAndConcurrentChange() {
        ClientService service=new ClientService(clients,users);
        ClientEntity c=bound();c.setBoundUserId(8L);when(clients.selectById(3L)).thenReturn(c);
        assertThrows(BusinessException.class,()->service.bind(3,7));verify(clients,never()).bind(anyLong(),anyLong());
        c.setBoundUserId(null);when(clients.bind(3,7)).thenReturn(0);
        assertThrows(BusinessException.class,()->service.bind(3,7));
    }
    @Test void bindingRejectsMissingAndDisabledUser() {
        ClientService service=new ClientService(clients,users);
        assertThrows(BusinessException.class,()->service.bind(3,100));
        user.setStatus("DISABLED");assertThrows(BusinessException.class,()->service.bind(3,7));
        verify(clients,never()).bind(anyLong(),anyLong());
    }
    @Test void registrationReturnsPersistedIdentity() {
        ClientService service=new ClientService(clients,users);when(clients.findByMachineId(MACHINE)).thenReturn(bound());
        var first=service.register(MACHINE," fixture machine ");var second=service.register(MACHINE,"fixture machine");
        assertEquals(first.id(),second.id());assertEquals("BOUND",second.status());
        verify(clients,times(2)).register(MACHINE,"fixture machine");
    }
}
